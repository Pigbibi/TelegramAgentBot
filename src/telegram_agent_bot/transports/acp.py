"""JSON-RPC 2.0 over stdio transport for ACP (`agy acp`) and Codex `app-server`."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import contextlib
import json
import os
from typing import Any

from ..config import SENSITIVE_ENV_VARS


class JsonRpcError(RuntimeError):
    """Raised when the remote JSON-RPC server returns an error payload."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class JsonRpcStdioClient:
    """Minimal async JSON-RPC 2.0 stdio client for structured agent servers."""

    def __init__(self, argv: Sequence[str], *, cwd: str | None = None) -> None:
        self._argv = list(argv)
        self._cwd = cwd
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def start(self) -> None:
        """Spawn the stdio server process and begin reading messages."""
        if self._process is not None:
            return
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in SENSITIVE_ENV_VARS
        }
        self._process = await asyncio.create_subprocess_exec(
            *self._argv,
            cwd=self._cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                raw_line = await self._process.stdout.readline()
                if not raw_line:
                    break
                try:
                    message = json.loads(raw_line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                msg_id = message.get("id")
                if msg_id is not None:
                    if isinstance(msg_id, int) and msg_id in self._pending:
                        future = self._pending.pop(msg_id)
                        if not future.done():
                            if "error" in message and isinstance(
                                message["error"], dict
                            ):
                                err = message["error"]
                                future.set_exception(
                                    JsonRpcError(
                                        int(err.get("code", -1)),
                                        str(err.get("message", "Unknown error")),
                                        err.get("data"),
                                    )
                                )
                            else:
                                future.set_result(message.get("result"))
                    continue
                await self.notifications.put(message)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(EOFError("JSON-RPC stdio server closed"))
            self._pending.clear()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> Any:
        """Send one JSON-RPC request and await its result."""
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("JsonRpcStdioClient is not started")
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        self._process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self._process.stdin.drain()
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a one-way JSON-RPC notification."""
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("JsonRpcStdioClient is not started")
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self._process.stdin.drain()

    async def close(self) -> None:
        """Terminate the stdio server and cancel the reader task."""
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        if self._process is not None:
            if self._process.returncode is None:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    self._process.kill()
                    with contextlib.suppress(ProcessLookupError):
                        await self._process.wait()
            self._process = None
