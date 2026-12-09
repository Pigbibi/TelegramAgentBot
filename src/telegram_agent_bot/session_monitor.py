"""Session monitoring service for agent transcript files.

Scans supported transcript roots recursively, auto-binds newly discovered
sessions to matching tmux windows by cwd, and emits parsed messages to the bot.
"""

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiofiles

from .agent_profile import AGENT_ANTIGRAVITY, AGENT_CURSOR, normalize_agent_type
from .account_manager import list_account_homes
from .config import config
from .handlers.delivery_errors import PermanentDeliveryError
from .monitor_state import MonitorState, TrackedSession
from .session import (
    _cursor_projects_root,
    _cursor_transcript_dir,
    _is_shell_pane_command,
    _iter_transcript_roots,
    _session_ids_match,
)
from .tmux_manager import tmux_manager
from .transcript_parser import PendingToolInfo, TranscriptParser
from .transcript_reader import (
    antigravity_brain_roots,
    read_antigravity_conversation_cwd,
)
from .utils import is_subagent_transcript, read_cwd_from_jsonl

logger = logging.getLogger(__name__)
_ENTRY_END_OFFSET_KEY = "_telegram_agent_bot_end_offset"
_DISPATCH_GROUP_TIMEOUT_SECONDS = 120.0
_DISPATCH_GROUP_SOFT_TIME_SECONDS = 20.0
_DISPATCH_GROUP_MAX_MESSAGES = 8
_DISPATCH_RETRY_INITIAL_SECONDS = 15.0
_DISPATCH_RETRY_MAX_SECONDS = 300.0
_SESSION_DISCOVERY_INTERVAL_SECONDS = 5.0
_CURSOR_PROJECTS_ROOT = _cursor_projects_root()
_ANTIGRAVITY_BRAIN_ROOTS = antigravity_brain_roots()


@dataclass
class SessionInfo:
    """Information about a Codex session transcript file."""

    session_id: str
    file_path: Path
    cwd: str = ""


@dataclass
class NewMessage:
    """A new parsed message ready for Telegram delivery."""

    session_id: str
    text: str
    is_complete: bool
    content_type: str = "text"
    tool_use_id: str | None = None
    role: str = "assistant"
    tool_name: str | None = None
    image_data: list[tuple[str, bytes]] | None = None
    source_offset: int = 0
    error_code: str | None = None


class SessionMonitor:
    """Monitor Codex transcripts and auto-bind them to tmux windows."""

    def __init__(
        self,
        projects_path: Path | None = None,
        poll_interval: float | None = None,
        state_file: Path | None = None,
    ) -> None:
        self.projects_path = (
            projects_path if projects_path is not None else config.codex_projects_path
        )
        self.poll_interval = (
            poll_interval if poll_interval is not None else config.monitor_poll_interval
        )
        self.state = MonitorState(state_file=state_file or config.monitor_state_file)
        self.state.load()
        self._running = False
        self._task: asyncio.Task | None = None
        self._message_callback: Callable[[NewMessage], Awaitable[None]] | None = None
        self._pending_tools: dict[str, dict[str, PendingToolInfo]] = {}
        self._file_mtimes: dict[str, float] = {}
        self._file_cwds: dict[str, str] = {}
        self._session_file_cache: list[Path] | None = None
        self._session_file_cache_cwds: frozenset[str] | None = None
        self._active_antigravity_cwds: set[str] = set()
        self._session_file_cache_refresh_after = 0.0
        self._deferred_state_updates: dict[str, TrackedSession] = {}
        self._dispatch_failure_counts: dict[str, int] = {}
        self._dispatch_retry_after: dict[str, float] = {}
        self._permanent_delivery_blocks: dict[str, tuple[int, int]] = {}
        self._last_dispatch_failed_session_ids: set[str] = set()
        self._last_dispatch_successful_session_ids: set[str] = set()

    def set_message_callback(
        self, callback: Callable[[NewMessage], Awaitable[None]]
    ) -> None:
        self._message_callback = callback

    @staticmethod
    def _is_complete_json_line(line: str) -> bool:
        """Return True when a line is valid JSON, even if it is not a message."""
        try:
            json.loads(line)
        except json.JSONDecodeError:
            return False
        return True

    @staticmethod
    def _normalize_path(path_str: str) -> str:
        """Normalize cwd values for stable comparisons."""
        try:
            return str(Path(path_str).resolve())
        except OSError:
            return path_str

    @staticmethod
    def _window_id_sort_key(window_id: str) -> tuple[int, str]:
        """Sort tmux window ids numerically, newest last."""
        if window_id.startswith("@") and window_id[1:].isdigit():
            return (int(window_id[1:]), window_id)
        return (10**9, window_id)

    @staticmethod
    def _is_account_home_transcript(file_path: Path) -> bool:
        """Return whether a transcript lives under a telegram-agent-bot account home."""
        try:
            resolved = file_path.resolve()
        except OSError:
            resolved = file_path
        for account_home in list_account_homes():
            try:
                if resolved.is_relative_to(account_home.resolve()):
                    return True
            except OSError:
                continue
        return False

    @staticmethod
    def _is_cursor_transcript(
        file_path: Path,
        *,
        root: Path | None = None,
    ) -> bool:
        projects_root = root or _CURSOR_PROJECTS_ROOT
        try:
            relative = file_path.resolve().relative_to(projects_root.resolve())
        except (OSError, ValueError):
            return False
        return len(relative.parts) == 4 and relative.parts[1] == "agent-transcripts"

    @staticmethod
    def _antigravity_transcript_parts(
        file_path: Path,
        *,
        roots: tuple[Path, ...] | None = None,
    ) -> tuple[Path, str] | None:
        """Return (brain_root, conversation_id) when file_path is an Antigravity transcript."""
        brain_roots = roots if roots is not None else _ANTIGRAVITY_BRAIN_ROOTS
        for brain_root in brain_roots:
            try:
                relative = file_path.resolve().relative_to(brain_root.resolve())
            except (OSError, ValueError):
                continue
            if (
                len(relative.parts) == 4
                and relative.parts[1] == ".system_generated"
                and relative.parts[2] == "logs"
                and relative.parts[3] == "transcript.jsonl"
            ):
                return brain_root, relative.parts[0]
        return None

    @classmethod
    def _is_antigravity_transcript(
        cls,
        file_path: Path,
        *,
        roots: tuple[Path, ...] | None = None,
    ) -> bool:
        return cls._antigravity_transcript_parts(file_path, roots=roots) is not None

    @classmethod
    def _can_auto_bind_transcript(cls, file_path: Path) -> bool:
        """Avoid auto-binding unrelated local Codex history when accounts exist."""
        if is_subagent_transcript(file_path):
            return False
        if cls._is_cursor_transcript(file_path):
            return True
        if cls._is_antigravity_transcript(file_path):
            return True
        account_homes = list_account_homes()
        if not account_homes:
            return True
        return cls._is_account_home_transcript(file_path)

    @staticmethod
    def _is_older_than_pending_launch(
        file_path: Path | None,
        state: Any,
        *,
        tolerance_seconds: float = 1.0,
    ) -> bool:
        """Return True when a transcript predates a pending fresh window launch."""
        launch_started_at = float(getattr(state, "launch_started_at", 0.0) or 0.0)
        if not file_path or not launch_started_at or getattr(state, "session_id", ""):
            return False
        try:
            return file_path.stat().st_mtime + tolerance_seconds < launch_started_at
        except OSError:
            return False

    async def _get_active_cwds(self) -> set[str]:
        """Get normalized cwds of all active tmux windows."""
        cwds = set()
        windows = await tmux_manager.list_windows()
        for window in windows:
            cwds.add(self._normalize_path(window.cwd))
        return cwds

    async def _get_active_agent_cwds(self, target_agent_type: str) -> set[str]:
        """Return working directories owned by live panes of one agent type."""
        from .session import session_manager

        cwds: set[str] = set()
        for window in await tmux_manager.list_windows():
            window_id = getattr(window, "window_id", "")
            if not window_id:
                continue
            state = session_manager.get_window_state(window_id)
            agent_type = normalize_agent_type(
                getattr(state, "agent_type", "") or config.agent_type
            )
            if agent_type == target_agent_type:
                cwds.add(str(window.cwd))
        return cwds

    async def _get_active_cursor_cwds(self) -> set[str]:
        """Return working directories owned by live Cursor Agent panes."""
        return await self._get_active_agent_cwds(AGENT_CURSOR)

    async def _get_active_antigravity_cwds(self) -> set[str]:
        """Return working directories owned by live Antigravity panes."""
        return await self._get_active_agent_cwds(AGENT_ANTIGRAVITY)

    @staticmethod
    def _cursor_transcript_cwd(
        file_path: Path,
        active_cwds: set[str],
        *,
        root: Path | None = None,
    ) -> str:
        """Match Cursor's workspace-slug transcript path to a live cwd."""
        projects_root = root or _CURSOR_PROJECTS_ROOT
        try:
            parts = file_path.resolve().relative_to(projects_root.resolve()).parts
        except (OSError, ValueError):
            return ""
        if (
            len(parts) != 4
            or parts[1] != "agent-transcripts"
            or parts[-2] != file_path.stem
        ):
            return ""

        matches = [
            cwd
            for cwd in active_cwds
            if Path(cwd).as_posix().lstrip("/").replace("/", "-") == parts[0]
        ]
        return matches[0] if len(matches) == 1 else ""

    def _iter_session_files(self, active_cursor_cwds: set[str]) -> list[Path]:
        """Recursively find candidate transcript files under supported roots."""
        files: list[Path] = []
        seen: set[str] = set()
        roots = _iter_transcript_roots()
        roots.extend(
            _cursor_transcript_dir(cwd, root=_CURSOR_PROJECTS_ROOT)
            for cwd in active_cursor_cwds
        )
        if self._active_antigravity_cwds:
            roots.extend(_ANTIGRAVITY_BRAIN_ROOTS)

        for base_path in roots:
            base_path = base_path.expanduser()
            if not base_path.exists():
                continue

            if base_path in _ANTIGRAVITY_BRAIN_ROOTS:
                candidates = base_path.glob("*/.system_generated/logs/transcript.jsonl")
            else:
                candidates = base_path.rglob("*.jsonl")

            for jsonl_file in candidates:
                if not jsonl_file.is_file():
                    continue
                lower_name = jsonl_file.name.lower()
                if "index" in lower_name or "history" in lower_name:
                    continue
                key = str(jsonl_file.resolve())
                if key in seen:
                    continue
                seen.add(key)
                files.append(jsonl_file)
        return files

    def _get_session_files(self, active_cursor_cwds: set[str]) -> list[Path]:
        """Reuse transcript discovery results between bounded refreshes."""
        now = time.monotonic()
        cache_key = frozenset(active_cursor_cwds) | frozenset(
            f"agy:{cwd}" for cwd in self._active_antigravity_cwds
        )
        if (
            self._session_file_cache is not None
            and self._session_file_cache_cwds == cache_key
            and now < self._session_file_cache_refresh_after
        ):
            return self._session_file_cache

        self._session_file_cache = self._iter_session_files(active_cursor_cwds)
        self._session_file_cache_cwds = cache_key
        self._session_file_cache_refresh_after = (
            now + _SESSION_DISCOVERY_INTERVAL_SECONDS
        )
        return self._session_file_cache

    @staticmethod
    def _is_usage_limit_payload(payload: dict[str, Any]) -> bool:
        if payload.get("type") == "error":
            return payload.get("codex_error_info") == "usage_limit_exceeded"

        if payload.get("type") == "token_count":
            rate_limits = payload.get("rate_limits")
            if not isinstance(rate_limits, dict):
                return False

            rate_limit_reached_type = rate_limits.get("rate_limit_reached_type")
            if isinstance(rate_limit_reached_type, str) and rate_limit_reached_type:
                return True

        return False

    @staticmethod
    def _extract_usage_limit_message(line: str) -> str | None:
        """Extract a human-readable message from a usage_limit_exceeded event."""
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return None

        if data.get("type") != "event_msg":
            return None

        payload = data.get("payload")
        if not isinstance(payload, dict):
            return None

        if not SessionMonitor._is_usage_limit_payload(payload):
            return None

        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return "You've hit your usage limit."

    async def scan_projects(self) -> list[SessionInfo]:
        """Scan transcripts whose cwd matches a live tmux window."""
        active_cwds = await self._get_active_cwds()
        active_cursor_cwds = await self._get_active_cursor_cwds()
        self._active_antigravity_cwds = await self._get_active_antigravity_cwds()
        sessions: list[SessionInfo] = []
        present_paths: set[str] = set()

        for jsonl_file in self._get_session_files(active_cursor_cwds):
            file_key = str(jsonl_file)
            present_paths.add(file_key)
            agy_parts = self._antigravity_transcript_parts(jsonl_file)
            session_id = agy_parts[1] if agy_parts is not None else jsonl_file.stem
            file_cwd = self._file_cwds.get(file_key, "")
            if not file_cwd:
                if agy_parts is not None:
                    brain_root, conv_id = agy_parts
                    raw_cwd, is_subagent = await asyncio.to_thread(
                        read_antigravity_conversation_cwd,
                        conv_id,
                        brain_root=brain_root,
                    )
                    if is_subagent:
                        continue
                    if not raw_cwd:
                        raw_cwd = await asyncio.to_thread(
                            read_cwd_from_jsonl,
                            jsonl_file,
                        )
                elif self._is_cursor_transcript(jsonl_file):
                    raw_cwd = self._cursor_transcript_cwd(
                        jsonl_file,
                        active_cursor_cwds,
                    )
                else:
                    raw_cwd = await asyncio.to_thread(
                        read_cwd_from_jsonl,
                        jsonl_file,
                    )
                if raw_cwd:
                    # A Codex session's cwd is immutable metadata. Caching it avoids
                    # reopening every historical transcript or resolving its cwd on
                    # every monitor poll.
                    file_cwd = self._normalize_path(raw_cwd)
                    self._file_cwds[file_key] = file_cwd
            if not file_cwd:
                continue
            if file_cwd not in active_cwds:
                continue
            sessions.append(
                SessionInfo(session_id=session_id, file_path=jsonl_file, cwd=file_cwd)
            )

        if len(self._file_cwds) > len(present_paths):
            self._file_cwds = {
                path: cwd
                for path, cwd in self._file_cwds.items()
                if path in present_paths
            }

        sessions.sort(
            key=lambda session: session.file_path.stat().st_mtime,
            reverse=True,
        )
        return sessions

    async def _read_new_lines(
        self, session: TrackedSession, file_path: Path
    ) -> tuple[list[dict], list[str]]:
        """Read incremental JSONL entries and keep offsets at valid boundaries."""
        new_entries: list[dict] = []
        usage_limit_messages: list[str] = []
        try:
            async with aiofiles.open(file_path, "r", encoding="utf-8") as file_obj:
                await file_obj.seek(0, 2)
                file_size = await file_obj.tell()

                if session.last_byte_offset > file_size:
                    logger.info(
                        "File truncated for session %s (offset %d > size %d). Resetting.",
                        session.session_id,
                        session.last_byte_offset,
                        file_size,
                    )
                    session.last_byte_offset = 0

                await file_obj.seek(session.last_byte_offset)

                if session.last_byte_offset > 0:
                    first_char = await file_obj.read(1)
                    if first_char and first_char != "{":
                        logger.warning(
                            "Corrupted offset %d in session %s, scanning to next line",
                            session.last_byte_offset,
                            session.session_id,
                        )
                        await file_obj.readline()
                        session.last_byte_offset = await file_obj.tell()
                        return [], []
                    await file_obj.seek(session.last_byte_offset)

                safe_offset = session.last_byte_offset
                async for line in file_obj:
                    line_end_offset = await file_obj.tell()
                    usage_limit_text = self._extract_usage_limit_message(line)
                    if usage_limit_text:
                        usage_limit_messages.append(usage_limit_text)

                    data = TranscriptParser.parse_line(line)
                    if data:
                        data[_ENTRY_END_OFFSET_KEY] = line_end_offset
                        new_entries.append(data)
                        safe_offset = line_end_offset
                    elif not line.strip():
                        safe_offset = line_end_offset
                    elif self._is_complete_json_line(line):
                        safe_offset = line_end_offset
                    elif line.strip():
                        logger.warning(
                            "Partial JSONL line in session %s, will retry next cycle",
                            session.session_id,
                        )
                        break

                session.last_byte_offset = safe_offset
        except OSError as exc:
            logger.error("Error reading session file %s: %s", file_path, exc)

        return new_entries, usage_limit_messages

    async def _auto_bind_session_to_window(
        self,
        session_id: str,
        project_path: str,
        session_manager: Any,
        *,
        session_file: Path | None = None,
    ) -> None:
        """Bind one discovered session to at most one matching tmux window."""
        if session_file and not self._can_auto_bind_transcript(session_file):
            return

        normalized_project_path = self._normalize_path(project_path)
        if not normalized_project_path:
            return

        for _user_id, _thread_id, window_id in session_manager.iter_thread_bindings():
            state = session_manager.get_window_state(window_id)
            if _session_ids_match(state.session_id, session_id):
                return

        windows = await tmux_manager.list_windows()
        matching_windows = [
            window
            for window in windows
            if self._normalize_path(window.cwd) == normalized_project_path
            and not _is_shell_pane_command(
                (getattr(window, "pane_current_command", "") or "").strip()
            )
            and not self._is_older_than_pending_launch(
                session_file,
                session_manager.get_window_state(window.window_id),
            )
        ]
        if not matching_windows:
            return

        bound_window_ids = {
            window_id
            for _user_id, _thread_id, window_id in session_manager.iter_thread_bindings()
        }

        candidate_windows = [
            window
            for window in matching_windows
            if window.window_id in bound_window_ids
            and not session_manager.get_window_state(window.window_id).session_id
        ]
        if not candidate_windows:
            candidate_windows = [
                window
                for window in matching_windows
                if not session_manager.get_window_state(window.window_id).session_id
            ]
        if not candidate_windows:
            stale_bound_windows = []
            for window in matching_windows:
                if window.window_id not in bound_window_ids:
                    continue
                state = session_manager.get_window_state(window.window_id)
                if state.session_id and (
                    self._normalize_path(state.cwd) != normalized_project_path
                ):
                    stale_bound_windows.append(window)
            candidate_windows = stale_bound_windows
        if not candidate_windows:
            return

        candidate = max(
            candidate_windows,
            key=lambda window: self._window_id_sort_key(window.window_id or ""),
        )
        logger.info(
            "Auto-binding session %s to window %s (%s)",
            session_id,
            candidate.window_id,
            candidate.window_name,
        )
        session_manager.register_session_to_window(
            candidate.window_id,
            session_id,
            project_path,
            window_name=candidate.window_name,
            persist_session_map=True,
        )

    def commit_deferred_state_updates(
        self, session_ids: set[str] | None = None
    ) -> None:
        """Persist monitor offsets after queued Telegram delivery completes."""
        if not self._deferred_state_updates:
            return

        if session_ids is None:
            selected_session_ids = set(self._deferred_state_updates)
        else:
            selected_session_ids = session_ids

        for session_id in selected_session_ids:
            tracked = self._deferred_state_updates.pop(session_id, None)
            if tracked is None:
                continue
            self.state.update_session(tracked)
        self.state.save_if_dirty()

    def discard_deferred_state_updates(
        self, session_ids: set[str] | None = None
    ) -> None:
        """Drop uncommitted offsets so undelivered transcript lines can replay."""
        if session_ids is None:
            self._deferred_state_updates.clear()
            return
        for session_id in session_ids:
            self._deferred_state_updates.pop(session_id, None)

    def commit_delivered_message_offset(
        self,
        session_id: str,
        source_offset: int,
    ) -> None:
        """Persist progress through one message after Telegram delivery is acked."""
        if source_offset <= 0:
            return
        tracked = self._deferred_state_updates.get(session_id)
        if tracked is None:
            return
        partial = replace(
            tracked,
            last_byte_offset=min(source_offset, tracked.last_byte_offset),
        )
        self.state.update_session(partial)
        self.state.save_if_dirty()

    @staticmethod
    def _initial_offset_from_user_window_offsets(
        session_id: str,
        file_path: Path,
        session_manager: Any,
    ) -> int:
        """Return a safe resume offset for an already-bound session.

        When monitor_state loses or falls behind a tracked session but Telegram
        has already advanced bound window offsets, reading older bytes replays
        old output. Reuse the earliest delivered offset among currently bound
        recipients so one recipient's later offset cannot skip another
        recipient that still needs older transcript bytes.
        """
        try:
            file_size = file_path.stat().st_size
        except OSError:
            file_size = 0

        user_window_offsets = getattr(session_manager, "user_window_offsets", {})
        if not isinstance(user_window_offsets, dict):
            return 0
        user_window_offset_sessions = getattr(
            session_manager, "user_window_offset_sessions", {}
        )
        if not isinstance(user_window_offset_sessions, dict):
            return 0

        offsets: list[int] = []
        for user_id, _thread_id, window_id in session_manager.iter_thread_bindings():
            state = session_manager.get_window_state(window_id)
            if not _session_ids_match(getattr(state, "session_id", ""), session_id):
                continue
            user_offsets = user_window_offsets.get(user_id, {})
            if not isinstance(user_offsets, dict):
                continue
            user_sessions = user_window_offset_sessions.get(user_id, {})
            if not isinstance(user_sessions, dict):
                continue
            recorded_session_id = user_sessions.get(window_id)
            if not isinstance(recorded_session_id, str) or not _session_ids_match(
                recorded_session_id, session_id
            ):
                continue
            offset = user_offsets.get(window_id)
            if isinstance(offset, int) and 0 < offset <= file_size:
                offsets.append(offset)

        return min(offsets, default=0)

    async def check_for_updates(
        self,
        skipped_session_ids: set[str],
        *,
        save_state: bool = True,
    ) -> list[NewMessage]:
        """Check tracked Codex sessions for new parsed entries."""
        new_messages: list[NewMessage] = []
        if not save_state:
            self._deferred_state_updates.clear()
        sessions = await self.scan_projects()

        from .session import session_manager

        for session_info in sessions:
            if session_info.session_id in skipped_session_ids:
                continue
            try:
                project_path = session_info.cwd
                tracked = self.state.get_session(session_info.session_id)
                if tracked is None:
                    initial_offset = self._initial_offset_from_user_window_offsets(
                        session_info.session_id,
                        session_info.file_path,
                        session_manager,
                    )
                    if initial_offset:
                        logger.warning(
                            "Initialized missing monitor offset for session %s from "
                            "user window offset: %d",
                            session_info.session_id,
                            initial_offset,
                        )
                    tracked = TrackedSession(
                        session_id=session_info.session_id,
                        file_path=str(session_info.file_path),
                        last_byte_offset=initial_offset,
                    )
                    if save_state:
                        self.state.update_session(tracked)

                    if not project_path:
                        project_path = await asyncio.to_thread(
                            read_cwd_from_jsonl,
                            session_info.file_path,
                        )
                elif not save_state:
                    tracked = replace(tracked)

                if tracked.file_path != str(session_info.file_path):
                    tracked.file_path = str(session_info.file_path)

                resume_offset = self._initial_offset_from_user_window_offsets(
                    session_info.session_id,
                    session_info.file_path,
                    session_manager,
                )
                if resume_offset > tracked.last_byte_offset:
                    logger.warning(
                        "Fast-forwarded stale monitor offset for session %s from "
                        "%d to user window offset %d",
                        session_info.session_id,
                        tracked.last_byte_offset,
                        resume_offset,
                    )
                    tracked.last_byte_offset = resume_offset
                    if save_state:
                        self.state.update_session(tracked)

                if project_path and not session_manager.has_bound_thread_for_session(
                    session_info.session_id
                ):
                    await self._auto_bind_session_to_window(
                        session_info.session_id,
                        project_path,
                        session_manager,
                        session_file=session_info.file_path,
                    )

                try:
                    stat_result = session_info.file_path.stat()
                except OSError:
                    continue

                current_mtime = stat_result.st_mtime
                current_size = stat_result.st_size
                last_mtime = self._file_mtimes.get(session_info.session_id, 0.0)
                if (
                    current_mtime <= last_mtime
                    and current_size <= tracked.last_byte_offset
                ):
                    continue

                new_entries, usage_limit_messages = await self._read_new_lines(
                    tracked, session_info.file_path
                )
                self._file_mtimes[session_info.session_id] = current_mtime

                for usage_limit_text in usage_limit_messages:
                    new_messages.append(
                        NewMessage(
                            session_id=session_info.session_id,
                            text=usage_limit_text,
                            is_complete=True,
                            content_type="usage_limit",
                            role="assistant",
                        )
                    )

                carry = self._pending_tools.get(session_info.session_id, {})
                parsed_entries, remaining = TranscriptParser.parse_entries(
                    new_entries,
                    pending_tools=carry,
                )
                if remaining:
                    self._pending_tools[session_info.session_id] = remaining
                else:
                    self._pending_tools.pop(session_info.session_id, None)

                for entry in parsed_entries:
                    if not entry.text and not entry.image_data:
                        continue
                    if entry.role == "user" and not config.show_user_messages:
                        continue
                    new_messages.append(
                        NewMessage(
                            session_id=session_info.session_id,
                            text=entry.text,
                            is_complete=True,
                            content_type=entry.content_type,
                            tool_use_id=entry.tool_use_id,
                            role=entry.role,
                            tool_name=entry.tool_name,
                            image_data=entry.image_data,
                            source_offset=entry.source_offset,
                            error_code=entry.error_code,
                        )
                    )

                if save_state:
                    self.state.update_session(tracked)
                else:
                    self._deferred_state_updates[tracked.session_id] = replace(tracked)
            except OSError as exc:
                logger.debug(
                    "Error processing session %s: %s",
                    session_info.session_id,
                    exc,
                )

        if save_state:
            self.state.save_if_dirty()
        return new_messages

    async def _dispatch_new_messages(self, messages: list[NewMessage]) -> set[str]:
        """Dispatch transcript messages without letting one session starve others.

        Message queue workers already preserve Telegram ordering per topic. The
        monitor should still preserve ordering within each Codex session, but it
        should not make an unrelated topic wait behind a large backlog from
        another session.
        """
        self._last_dispatch_failed_session_ids = set()
        self._last_dispatch_successful_session_ids = set()
        callback = self._message_callback
        if not messages or callback is None:
            if messages:
                logger.warning(
                    "Cannot dispatch %d transcript message(s): no callback",
                    len(messages),
                )
            return set()

        groups: dict[str, list[NewMessage]] = {}
        for message in messages:
            groups.setdefault(message.session_id, []).append(message)

        async def _dispatch_group(
            session_id: str,
            group: list[NewMessage],
        ) -> tuple[str, bool]:
            started_at = time.monotonic()
            for index, message in enumerate(group):
                if index >= _DISPATCH_GROUP_MAX_MESSAGES:
                    logger.info(
                        "Pausing transcript dispatch for session %s after %d/%d "
                        "message(s); remaining messages will retry next poll",
                        session_id,
                        index,
                        len(group),
                    )
                    return session_id, False

                await callback(message)
                self.commit_delivered_message_offset(
                    session_id,
                    message.source_offset,
                )

                delivered_count = index + 1
                if (
                    delivered_count < len(group)
                    and time.monotonic() - started_at
                    >= _DISPATCH_GROUP_SOFT_TIME_SECONDS
                ):
                    logger.info(
                        "Pausing transcript dispatch for session %s after %.1fs "
                        "and %d/%d message(s); remaining messages will retry next poll",
                        session_id,
                        time.monotonic() - started_at,
                        delivered_count,
                        len(group),
                    )
                    return session_id, False

            return session_id, True

        tasks = {
            session_id: asyncio.create_task(
                asyncio.wait_for(
                    _dispatch_group(session_id, group),
                    timeout=_DISPATCH_GROUP_TIMEOUT_SECONDS,
                )
            )
            for session_id, group in groups.items()
        }
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)

        dispatched_session_ids: set[str] = set()
        for session_id, result in zip(tasks, results, strict=True):
            if isinstance(result, asyncio.TimeoutError):
                self._last_dispatch_failed_session_ids.add(session_id)
                logger.warning(
                    "Timed out dispatching transcript messages for session %s; "
                    "leaving monitor offset uncommitted for retry",
                    session_id,
                )
                continue
            if isinstance(result, PermanentDeliveryError):
                if result.user_id is not None and result.thread_id is not None:
                    self._permanent_delivery_blocks[session_id] = (
                        result.user_id,
                        result.thread_id,
                    )
                else:
                    self._last_dispatch_failed_session_ids.add(session_id)
                logger.error(
                    "Permanently blocking transcript delivery for session %s "
                    "until its Telegram route is proven live: %s",
                    session_id,
                    result,
                )
                continue
            if isinstance(result, Exception):
                self._last_dispatch_failed_session_ids.add(session_id)
                logger.warning(
                    "Failed to dispatch transcript messages for session %s: %s; "
                    "leaving monitor offset uncommitted for retry",
                    session_id,
                    result,
                )
                continue
            if (
                not isinstance(result, tuple)
                or len(result) != 2
                or not isinstance(result[0], str)
                or not isinstance(result[1], bool)
            ):
                self._last_dispatch_failed_session_ids.add(session_id)
                logger.warning(
                    "Unexpected dispatch result for session %s: %r; "
                    "leaving monitor offset uncommitted for retry",
                    session_id,
                    result,
                )
                continue
            result_session_id, group_complete = result
            self._last_dispatch_successful_session_ids.add(result_session_id)
            if group_complete:
                dispatched_session_ids.add(result_session_id)

        return dispatched_session_ids

    def _sessions_in_dispatch_backoff(self, now: float | None = None) -> set[str]:
        """Return sessions whose failed Telegram delivery retry is not due yet."""
        current = time.monotonic() if now is None else now
        retrying = {
            session_id
            for session_id, retry_after in self._dispatch_retry_after.items()
            if retry_after > current
        }
        return retrying | set(self._permanent_delivery_blocks)

    def clear_permanent_delivery_block(
        self,
        user_id: int,
        thread_id: int | None,
    ) -> None:
        """Resume quarantined transcripts after a fresh inbound topic update."""
        target = (user_id, thread_id or 0)
        cleared = [
            session_id
            for session_id, blocked_target in self._permanent_delivery_blocks.items()
            if blocked_target == target
        ]
        for session_id in cleared:
            self._permanent_delivery_blocks.pop(session_id, None)
            self._dispatch_failure_counts.pop(session_id, None)
            self._dispatch_retry_after.pop(session_id, None)
        if cleared:
            logger.info(
                "Cleared permanent delivery block for user=%d thread=%s sessions=%s",
                user_id,
                thread_id,
                cleared,
            )

    def delivery_backlog_metrics(self) -> dict[str, tuple[int, int]]:
        """Return pending bytes and committed offsets for bound sessions."""
        from .session import session_manager

        backlog: dict[str, tuple[int, int]] = {}
        for session_id, tracked in self.state.tracked_sessions.items():
            if session_id in self._permanent_delivery_blocks:
                continue
            if not session_manager.has_bound_thread_for_session(session_id):
                continue
            try:
                current_size = Path(tracked.file_path).stat().st_size
            except OSError:
                continue
            pending_bytes = max(0, current_size - tracked.last_byte_offset)
            if pending_bytes:
                backlog[session_id] = (pending_bytes, tracked.last_byte_offset)
        return backlog

    def delivery_backlog_bytes(self) -> dict[str, int]:
        """Return undelivered transcript bytes for currently bound sessions."""
        return {
            session_id: pending_bytes
            for session_id, (
                pending_bytes,
                _offset,
            ) in self.delivery_backlog_metrics().items()
        }

    def _record_dispatch_results(
        self,
        failed_session_ids: set[str],
        successful_session_ids: set[str],
        *,
        now: float | None = None,
    ) -> None:
        """Back off failed destinations while retaining their unread offsets."""
        current = time.monotonic() if now is None else now
        for session_id in successful_session_ids:
            self._dispatch_failure_counts.pop(session_id, None)
            self._dispatch_retry_after.pop(session_id, None)
            self._permanent_delivery_blocks.pop(session_id, None)

        for session_id in failed_session_ids:
            failure_count = self._dispatch_failure_counts.get(session_id, 0) + 1
            self._dispatch_failure_counts[session_id] = failure_count
            multiplier = 2 ** min(failure_count - 1, 8)
            delay = min(
                _DISPATCH_RETRY_MAX_SECONDS,
                _DISPATCH_RETRY_INITIAL_SECONDS * multiplier,
            )
            self._dispatch_retry_after[session_id] = current + delay
            logger.warning(
                "Backing off transcript delivery for session %s for %.1fs "
                "after %d consecutive failure(s)",
                session_id,
                delay,
                failure_count,
            )

    async def _monitor_loop(self) -> None:
        """Poll recursively discovered transcripts and forward new messages."""
        logger.info("Monitor started (Aggressive Auto-Binding Mode)")

        from .session import session_manager

        cleared = session_manager.cleanup_duplicate_window_sessions()
        if cleared:
            logger.info("Cleared duplicate window sessions on startup: %s", cleared)

        while self._running:
            try:
                await session_manager.load_session_map()
                new_messages = await self.check_for_updates(
                    self._sessions_in_dispatch_backoff(),
                    save_state=False,
                )
                deferred_session_ids = set(self._deferred_state_updates)
                message_session_ids = {message.session_id for message in new_messages}
                if new_messages:
                    dispatched_session_ids = await self._dispatch_new_messages(
                        new_messages
                    )
                    self._record_dispatch_results(
                        self._last_dispatch_failed_session_ids,
                        self._last_dispatch_successful_session_ids,
                    )
                    self.commit_deferred_state_updates(
                        (deferred_session_ids - message_session_ids)
                        | dispatched_session_ids
                    )
                    self.discard_deferred_state_updates(
                        message_session_ids - dispatched_session_ids
                    )
                else:
                    self.commit_deferred_state_updates()
            except asyncio.CancelledError:
                self.discard_deferred_state_updates()
                raise
            except Exception as exc:
                self.discard_deferred_state_updates()
                logger.error("Loop error: %s", exc)
            await asyncio.sleep(self.poll_interval)

    def start(self) -> None:
        if self._running:
            logger.warning("Monitor already running")
            return
        self._running = True
        self._task = asyncio.create_task(self._monitor_loop())

    async def stop(self) -> None:
        self._running = False
        task = self._task
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._task = None
        self.discard_deferred_state_updates()
        self.state.save()
