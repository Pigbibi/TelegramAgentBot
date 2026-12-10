"""NDJSON (`--output-format stream-json`) structured transport for agent CLIs.

Supports Antigravity (`agy -p --output-format stream-json`) and Claude Code
(`claude -p --output-format stream-json`) without tmux pane scraping.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
import os
import shlex
import shutil
from typing import Any

from ..agent_profile import (
    AGENT_ANTIGRAVITY,
    AgentProfile,
    PERMISSION_ASK,
    PERMISSION_FULL,
)
from ..config import SENSITIVE_ENV_VARS
from ..providers import get_provider
from .base import AgentEvent, AgentEventKind


def parse_stream_json_line(
    line: str,
    *,
    fallback_session_id: str = "",
) -> list[AgentEvent]:
    """Parse one NDJSON line from Antigravity or Claude stream-json output."""
    stripped = line.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []

    session_id = str(
        data.get("conversation_id")
        or data.get("session_id")
        or fallback_session_id
        or ""
    )
    event_type = str(data.get("type") or "").lower()
    status = str(data.get("status") or "").upper()

    if event_type == "error" or status == "ERROR" or data.get("is_error") is True:
        message = str(
            data.get("error")
            or data.get("message")
            or data.get("result")
            or "Agent turn failed."
        ).strip()
        return [
            AgentEvent(
                kind=AgentEventKind.ERROR,
                session_id=session_id,
                text=message,
                error_code=str(data.get("code") or "stream_error"),
                raw=data,
            )
        ]

    events: list[AgentEvent] = []
    if event_type in {"assistant", "message"} and isinstance(data.get("message"), dict):
        content = data["message"].get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    events.append(
                        AgentEvent(
                            kind=AgentEventKind.TEXT,
                            session_id=session_id,
                            text=block["text"],
                            raw=data,
                        )
                    )
                elif btype == "thinking" and isinstance(block.get("thinking"), str):
                    events.append(
                        AgentEvent(
                            kind=AgentEventKind.THINKING,
                            session_id=session_id,
                            text=block["thinking"],
                            raw=data,
                        )
                    )
                elif btype == "tool_use":
                    events.append(
                        AgentEvent(
                            kind=AgentEventKind.TOOL_USE,
                            session_id=session_id,
                            tool_name=str(block.get("name") or ""),
                            tool_use_id=str(block.get("id") or ""),
                            text=json.dumps(block.get("input", {}), ensure_ascii=False),
                            raw=data,
                        )
                    )
        if events:
            return events

    response_text = data.get("response") or data.get("result") or data.get("text")
    if isinstance(response_text, str) and response_text.strip():
        events.append(
            AgentEvent(
                kind=AgentEventKind.TEXT,
                session_id=session_id,
                text=response_text.strip(),
                raw=data,
            )
        )

    if event_type in {"result", "turn_complete", "done"} or status == "SUCCESS":
        events.append(
            AgentEvent(
                kind=AgentEventKind.TURN_COMPLETE,
                session_id=session_id,
                raw=data,
            )
        )
    return events


class StreamJsonTransport:
    """Run headless structured turns via `--output-format stream-json`."""

    def __init__(
        self,
        profile: AgentProfile,
        *,
        command: str = "",
        cfg: Any | None = None,
    ) -> None:
        self.profile = profile
        self._provider = get_provider(profile.agent_type)
        self._base_command = command or (
            self._provider.configured_command(cfg)
            if cfg is not None
            else self._provider.capabilities.cli_default_command
        )
        self._process: asyncio.subprocess.Process | None = None

    def build_argv(self, prompt: str, *, session_id: str = "") -> list[str]:
        """Build the subprocess argv for one headless stream-json turn."""
        cleaned_command = self._provider.strip_permission_options(self._base_command)
        parts = shlex.split(cleaned_command)
        if not parts:
            parts = [self._provider.capabilities.cli_default_command]
        resolved = shutil.which(parts[0])
        if resolved:
            parts[0] = resolved
        argv = [*parts, "-p", prompt, "--output-format", "stream-json"]
        if self.profile.model:
            argv.extend(["--model", self.profile.model])
        if self.profile.reasoning_effort and self._provider.effort_flag:
            argv.extend([self._provider.effort_flag, self.profile.reasoning_effort])
        if self.profile.permission_mode == PERMISSION_ASK:
            if self._provider.ask_permission_args:
                argv.extend(shlex.split(self._provider.ask_permission_args))
        elif (
            self.profile.permission_mode == PERMISSION_FULL
            and self._provider.full_permission_flag
        ):
            argv.append(self._provider.full_permission_flag)
        if session_id:
            flag = (
                "--conversation"
                if self.profile.agent_type == AGENT_ANTIGRAVITY
                else "--resume"
            )
            argv.extend([flag, session_id])
        return argv

    @staticmethod
    def _sanitized_env() -> dict[str, str]:
        return {
            key: value
            for key, value in os.environ.items()
            if key not in SENSITIVE_ENV_VARS
        }

    async def run_turn(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: str = "",
    ) -> AsyncIterator[AgentEvent]:
        """Spawn the CLI in headless stream-json mode and yield normalized events."""
        argv = self.build_argv(prompt, session_id=session_id)
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._sanitized_env(),
        )
        self._process = process
        active_session_id = session_id
        stderr_task: asyncio.Task[str] | None = None
        try:
            assert process.stdout is not None
            stderr_task = (
                asyncio.create_task(self._drain_stderr(process.stderr))
                if process.stderr is not None
                else None
            )
            emitted_text = False
            while True:
                raw_line = await process.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace")
                for event in parse_stream_json_line(
                    line, fallback_session_id=active_session_id
                ):
                    if event.session_id:
                        active_session_id = event.session_id
                    if event.kind == AgentEventKind.TEXT:
                        is_summary_row = (
                            str(event.raw.get("type") or "").lower()
                            in {"result", "turn_complete", "done"}
                            or str(event.raw.get("status") or "").upper() == "SUCCESS"
                        )
                        if emitted_text and is_summary_row:
                            continue
                        emitted_text = True
                    yield event
            returncode = await process.wait()
            stderr_text = await stderr_task if stderr_task is not None else ""
            stderr_task = None
            if returncode != 0:
                yield AgentEvent(
                    kind=AgentEventKind.ERROR,
                    session_id=active_session_id,
                    text=stderr_text or f"Agent CLI exited with status {returncode}.",
                    error_code=f"exit_{returncode}",
                )
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    process.kill()
                    with contextlib.suppress(ProcessLookupError):
                        await process.wait()
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_task
            self._process = None

    @staticmethod
    async def _drain_stderr(
        stream: asyncio.StreamReader,
        *,
        max_bytes: int = 16_384,
    ) -> str:
        """Drain stderr concurrently to prevent OS pipe buffer deadlocks."""
        tail = bytearray()
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            tail.extend(chunk)
            if len(tail) > max_bytes:
                del tail[:-max_bytes]
        return tail.decode("utf-8", errors="replace").strip()

    async def cancel(self) -> None:
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=2.0)
            except (TimeoutError, ProcessLookupError):
                self._process.kill()

    async def close(self) -> None:
        await self.cancel()
