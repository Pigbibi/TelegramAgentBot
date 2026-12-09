"""JSONL transcript parser for Codex and Cursor Agent session files.

Parses Codex session JSONL files and extracts structured messages.
Handles: text, thinking, tool_use, tool_result, local_command, and user messages.
Tool pairing: tool_use blocks in assistant messages are matched with
tool_result blocks in subsequent user messages via tool_use_id.

Shared by session.py (history) and session_monitor.py (real-time).

Key classes: TranscriptParser (static methods), ParsedEntry, ParsedMessage, PendingToolInfo.
"""

import base64
import difflib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from .config import config

logger = logging.getLogger(__name__)


@dataclass
class ParsedMessage:
    """Parsed message from a transcript."""

    message_type: str  # "user", "assistant", "tool_use", "tool_result", etc.
    text: str  # Extracted text content
    tool_name: str | None = None  # For tool_use messages


@dataclass
class ParsedEntry:
    """A single parsed message entry ready for display."""

    role: str  # "user" | "assistant"
    text: str  # Already formatted text
    content_type: (
        str  # "text" | "thinking" | "tool_use" | "tool_result" | "local_command"
    )
    tool_use_id: str | None = None
    timestamp: str | None = None  # ISO timestamp from JSONL
    tool_name: str | None = (
        None  # For tool_use entries, the tool name (e.g. "AskUserQuestion")
    )
    image_data: list[tuple[str, bytes]] | None = (
        None  # For tool_result entries with images: (media_type, raw_bytes)
    )
    source_offset: int = 0
    error_code: str | None = None


@dataclass
class PendingToolInfo:
    """Information about a pending tool_use waiting for its tool_result."""

    summary: str  # Formatted tool summary (e.g. "**Read**(file.py)")
    tool_name: str  # Tool name (e.g. "Read", "Edit")
    input_data: Any = None  # Tool input parameters (for Edit to generate diff)


class TranscriptParser:
    """Parser for Codex and Cursor Agent JSONL session files.

    Expected JSONL entry structure:
    - type: "user" | "assistant" | "summary" | "file-history-snapshot" | ...
    - message.content: list of blocks (text, tool_use, tool_result, thinking)
    - sessionId, cwd, timestamp, uuid: Codex metadata fields
    - role/message: Cursor Agent message records

    Tool pairing model: tool_use blocks appear in assistant messages,
    matching tool_result blocks appear in the next user message (keyed by tool_use_id).
    """

    # Magic string constants
    _NO_CONTENT_PLACEHOLDER = "(no content)"
    _INTERRUPTED_TEXT = "[Request interrupted by user for tool use]"
    _INTERNAL_TOOL_NAMES = {
        "close_agent",
        "create_goal",
        "get_goal",
        "spawn_agent",
        "tool_search_tool",
        "wait_agent",
        "update_goal",
        "update_plan",
        "view_image",
        "viewimage",
    }
    _MAX_SUMMARY_LENGTH = 200
    _AUTH_ERROR_HINT_MARKERS = (
        "could not be refreshed",
        "log out and sign in again",
        "refresh token",
        "refresh_token_reused",
        "token_invalidated",
    )
    _AUTH_ERROR_HINT = "Use /agentlogin to start an agent device login from Telegram."
    _ENCRYPTED_REASONING_PLACEHOLDER = "Working on it…"

    @classmethod
    def is_encrypted_reasoning_placeholder(cls, text: str) -> bool:
        """Return whether text is the synthetic encrypted-reasoning placeholder."""
        stripped = (
            text.replace(cls.EXPANDABLE_QUOTE_START, "")
            .replace(cls.EXPANDABLE_QUOTE_END, "")
            .strip()
        )
        return stripped == cls._ENCRYPTED_REASONING_PLACEHOLDER

    @classmethod
    def _format_error_message(cls, message: str) -> str:
        """Format an agent runtime error for Telegram."""
        formatted = f"⚠️ Agent error: {message.strip()}"
        lowered = message.lower()
        if any(marker in lowered for marker in cls._AUTH_ERROR_HINT_MARKERS):
            formatted = f"{formatted}\n\n{cls._AUTH_ERROR_HINT}"
        return formatted

    @staticmethod
    def _extract_nested_text(content: Any) -> list[str]:
        """Collect text from both old and new Codex content blocks."""
        texts: list[str] = []

        if isinstance(content, str):
            if content:
                texts.append(content)
            return texts

        if isinstance(content, list):
            for item in content:
                texts.extend(TranscriptParser._extract_nested_text(item))
            return texts

        if not isinstance(content, dict):
            return texts

        text = content.get("text")
        if isinstance(text, str) and text:
            texts.append(text)

        nested_content = content.get("content")
        if nested_content is not None:
            texts.extend(TranscriptParser._extract_nested_text(nested_content))

        return texts

    @classmethod
    def _normalize_message_content(cls, content: Any) -> list[dict[str, str]]:
        """Normalize message content into legacy text blocks."""
        blocks: list[dict[str, str]] = []
        for text in cls._extract_nested_text(content):
            if text:
                blocks.append({"type": "text", "text": text})
        return blocks

    @classmethod
    def _build_message_entry(
        cls,
        *,
        role: str,
        timestamp: str | None,
        content: Any,
    ) -> dict | None:
        blocks = cls._normalize_message_content(content)
        text = "\n".join(block["text"] for block in blocks if block.get("text")).strip()
        if not text:
            return None

        return {
            "type": role,
            "role": role,
            "text": text,
            "timestamp": timestamp,
            "message": {
                "role": role,
                "content": blocks,
            },
        }

    @staticmethod
    def _load_function_arguments(arguments: Any) -> dict:
        """Decode Codex response_item function_call arguments."""
        if isinstance(arguments, dict):
            return arguments
        if isinstance(arguments, str) and arguments.strip():
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                return {"arguments": arguments}
            return parsed if isinstance(parsed, dict) else {"arguments": parsed}
        return {}

    @staticmethod
    def _display_tool_name(name: str) -> str:
        """Map Codex runtime tool names to compact Telegram labels."""
        return {
            "exec_command": "Bash",
            "write_stdin": "Wait",
        }.get(name, name)

    @classmethod
    def _is_internal_tool_name(cls, name: str | None) -> bool:
        if not isinstance(name, str):
            return False
        # Codex connector/app tools are exposed in transcripts with private
        # underscore-prefixed names (for example _list_repositories). These are
        # implementation details and should stay behind the Thinking status
        # instead of becoming persistent Telegram bubbles.
        return name.startswith("_") or name.lower() in cls._INTERNAL_TOOL_NAMES

    @staticmethod
    def _clean_runtime_tool_output(output: str) -> str:
        """Strip Codex runtime wrapper metadata from tool output text."""
        normalized = output.replace("\r\n", "\n")
        for marker in ("\nOutput:\n", "\nOutput:"):
            if marker in normalized:
                return normalized.rsplit(marker, 1)[1].strip()
        return output.strip()

    @classmethod
    def _normalize_reasoning(cls, payload: dict, timestamp: str | None) -> dict | None:
        """Normalize Codex reasoning into a visible thinking entry when allowed."""
        if not config.show_commentary_messages:
            return None

        texts: list[str] = []
        for key in ("summary", "content"):
            texts.extend(cls._extract_nested_text(payload.get(key)))
        thinking_text = "\n".join(
            text.strip() for text in texts if text.strip()
        ).strip()

        if not thinking_text:
            encrypted_content = payload.get("encrypted_content")
            if not isinstance(encrypted_content, str) or not encrypted_content:
                return None
            thinking_text = cls._ENCRYPTED_REASONING_PLACEHOLDER

        return {
            "type": "assistant",
            "role": "assistant",
            "timestamp": timestamp,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": thinking_text,
                    }
                ],
            },
        }

    @classmethod
    def _normalize_function_call(
        cls, payload: dict, timestamp: str | None
    ) -> dict | None:
        call_id = payload.get("call_id") or payload.get("id")
        raw_name = payload.get("name")
        if not isinstance(call_id, str) or not isinstance(raw_name, str):
            return None

        input_data = cls._load_function_arguments(payload.get("arguments"))
        if raw_name == "exec_command" and isinstance(input_data.get("cmd"), str):
            input_data = {**input_data, "command": input_data["cmd"]}
        elif raw_name == "write_stdin":
            chars = input_data.get("chars")
            input_data = {
                **input_data,
                "summary": "background terminal" if chars in (None, "") else "stdin",
            }

        return {
            "type": "assistant",
            "role": "assistant",
            "timestamp": timestamp,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": cls._display_tool_name(raw_name),
                        "input": input_data,
                    }
                ],
            },
        }

    @classmethod
    def _normalize_function_call_output(
        cls, payload: dict, timestamp: str | None
    ) -> dict | None:
        call_id = payload.get("call_id")
        if not isinstance(call_id, str):
            return None
        output = payload.get("output", "")
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)
        output = cls._clean_runtime_tool_output(output)
        return {
            "type": "user",
            "role": "user",
            "timestamp": timestamp,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": output,
                    }
                ],
            },
        }

    @classmethod
    def _extract_antigravity_user_text(cls, raw_content: str) -> str:
        """Extract the user prompt from an Antigravity USER_INPUT record."""
        match = re.search(
            r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
            raw_content,
            re.DOTALL,
        )
        if match:
            return match.group(1).strip()
        return raw_content.strip()

    @classmethod
    def _normalize_antigravity_entry(cls, data: dict) -> dict | None:
        """Normalize an Antigravity transcript.jsonl record into message shape."""
        entry_type = data.get("type")
        timestamp = data.get("created_at") or data.get("timestamp")
        if entry_type == "USER_INPUT":
            source = data.get("source")
            if source and source != "USER_EXPLICIT":
                return None
            raw_content = data.get("content")
            if not isinstance(raw_content, str):
                return None
            user_text = cls._extract_antigravity_user_text(raw_content)
            if not user_text:
                return None
            return cls._build_message_entry(
                role="user",
                timestamp=timestamp,
                content=user_text,
            )

        if entry_type == "PLANNER_RESPONSE":
            blocks: list[dict[str, Any]] = []
            thinking = data.get("thinking")
            if isinstance(thinking, str) and thinking.strip():
                blocks.append({"type": "thinking", "thinking": thinking.strip()})
            tool_calls = data.get("tool_calls")
            if isinstance(tool_calls, list):
                for idx, call in enumerate(tool_calls):
                    if not isinstance(call, dict):
                        continue
                    raw_name = call.get("name") or call.get("tool_name")
                    if not isinstance(raw_name, str) or not raw_name:
                        continue
                    call_id = str(
                        call.get("id")
                        or call.get("call_id")
                        or f"agy-tool-{data.get('step_index', 0)}-{idx}"
                    )
                    input_data = cls._load_function_arguments(
                        call.get("arguments") or call.get("args") or call.get("input")
                    )
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": cls._display_tool_name(raw_name),
                            "input": input_data,
                        }
                    )
            response_text = data.get("content")
            if not isinstance(response_text, str) or not response_text.strip():
                response_text = data.get("response")
            if isinstance(response_text, str) and response_text.strip():
                blocks.append({"type": "text", "text": response_text.strip()})
            if not blocks:
                return None
            return {
                "type": "assistant",
                "role": "assistant",
                "timestamp": timestamp,
                "message": {
                    "role": "assistant",
                    "content": blocks,
                },
            }
        return None

    @classmethod
    def parse_line(cls, line: str) -> dict | None:
        """Parse one JSONL line and normalize new Codex transcript formats."""
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return None

        if not isinstance(data, dict):
            return None

        entry_type = data.get("type")
        timestamp = data.get("timestamp")

        if entry_type in ("assistant", "user"):
            return data

        if entry_type in ("USER_INPUT", "PLANNER_RESPONSE"):
            return cls._normalize_antigravity_entry(data)

        # Cursor Agent stores JSONL records with role/message fields instead
        # of Codex's top-level type field. Normalize the shared message shape.
        role = data.get("role")
        if (
            entry_type is None
            and role in ("assistant", "user")
            and isinstance(data.get("message"), dict)
        ):
            data["type"] = role
            return data

        if entry_type == "response_item":
            payload = data.get("payload")
            if not isinstance(payload, dict):
                return None

            payload_type = payload.get("type")
            if payload_type == "reasoning":
                return cls._normalize_reasoning(payload, timestamp)
            if payload_type == "function_call":
                return cls._normalize_function_call(payload, timestamp)
            if payload_type == "function_call_output":
                return cls._normalize_function_call_output(payload, timestamp)
            if payload_type != "message":
                return None

            role = payload.get("role")
            if role not in ("assistant", "user"):
                return None

            if (
                role == "assistant"
                and payload.get("phase") == "commentary"
                and not config.show_commentary_messages
            ):
                return None

            return cls._build_message_entry(
                role=role,
                timestamp=timestamp,
                content=payload.get("content"),
            )

        if entry_type == "event_msg":
            payload = data.get("payload")
            if not isinstance(payload, dict):
                return None

            # Codex already emits assistant output as response_item/message.
            # When last_agent_message is present, task_complete repeats the
            # final answer, so skip it to avoid duplicate Telegram notifications
            # and duplicate history entries.  A null last_agent_message means
            # Codex ended without a final assistant message; emit a small
            # completion notice so Telegram topics do not look silently stuck.
            if payload.get("type") == "task_complete":
                last_agent_message = payload.get("last_agent_message")
                if isinstance(last_agent_message, str) and last_agent_message.strip():
                    return None

                error = payload.get("error")
                if isinstance(error, dict):
                    message = error.get("message")
                    if not isinstance(message, str) or not message.strip():
                        message = "The agent stopped before completing the task."
                    entry = cls._build_message_entry(
                        role="assistant",
                        timestamp=timestamp,
                        content=(
                            "⚠️ Agent stopped before completing the task: "
                            f"{message.strip()}"
                        ),
                    )
                    if entry is not None:
                        entry["agent_error"] = True
                        error_code = error.get("codex_error_info")
                        if isinstance(error_code, str) and error_code:
                            entry["agent_error_code"] = error_code
                    return entry

                return cls._build_message_entry(
                    role="assistant",
                    timestamp=timestamp,
                    content=(
                        "✅ Agent finished. No additional final message was emitted."
                    ),
                )

            if payload.get("type") == "error":
                if payload.get("codex_error_info") == "usage_limit_exceeded":
                    return None
                message = payload.get("message")
                if isinstance(message, str) and message.strip():
                    return cls._build_message_entry(
                        role="assistant",
                        timestamp=timestamp,
                        content=cls._format_error_message(message),
                    )

        if "role" in data and "text" in data:
            role = data.get("role")
            if role in ("assistant", "user"):
                return cls._build_message_entry(
                    role=role,
                    timestamp=timestamp,
                    content=data.get("text"),
                )

        return None

    @staticmethod
    def get_message_type(data: dict) -> str | None:
        """Get the message type from parsed data.

        Returns:
            Message type: "user", "assistant", "file-history-snapshot", etc.
        """
        return data.get("type")

    @staticmethod
    def is_user_message(data: dict) -> bool:
        """Check if this is a user message."""
        return data.get("type") == "user"

    @staticmethod
    def extract_text_only(content_list: list[Any]) -> str:
        """Extract only text content from structured content.

        This is used for Telegram notifications where we only want
        the actual text response, not tool calls or thinking.

        Args:
            content_list: List of content blocks

        Returns:
            Combined text content only
        """
        if not isinstance(content_list, list):
            if isinstance(content_list, str):
                return content_list
            return ""

        texts = []
        for item in content_list:
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    text = item.get("text", "")
                    if text:
                        texts.append(text)

        return "\n".join(texts)

    _RE_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")

    _RE_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>")
    _RE_LOCAL_STDOUT = re.compile(
        r"<local-command-stdout>(.*?)</local-command-stdout>", re.DOTALL
    )
    _RE_SYSTEM_TAGS = re.compile(
        r"<(bash-input|bash-stdout|bash-stderr|codex_internal_context|"
        r"local-command-caveat|system-reminder)"
    )

    @staticmethod
    def _format_edit_diff(old_string: str, new_string: str) -> str:
        """Generate a compact unified diff between old_string and new_string."""
        old_lines = old_string.splitlines(keepends=True)
        new_lines = new_string.splitlines(keepends=True)
        diff = difflib.unified_diff(old_lines, new_lines, lineterm="")
        # Skip the --- / +++ header lines
        result_lines: list[str] = []
        for line in diff:
            if line.startswith("---") or line.startswith("+++"):
                continue
            # Strip trailing newline for clean display
            result_lines.append(line.rstrip("\n"))
        return "\n".join(result_lines)

    @classmethod
    def format_tool_use_summary(cls, name: str, input_data: dict | Any) -> str:
        """Format a tool_use block into a brief summary line.

        Args:
            name: Tool name (e.g. "Read", "Write", "Bash")
            input_data: The tool input dict

        Returns:
            Formatted string like "**Read**(file.py)"
        """
        if not isinstance(input_data, dict):
            return f"**{name}**"

        # Pick a meaningful short summary based on tool name
        summary = ""
        if name in ("Read", "Glob"):
            summary = input_data.get("file_path") or input_data.get("pattern", "")
        elif name == "Write":
            summary = input_data.get("file_path", "")
        elif name in ("Edit", "NotebookEdit"):
            summary = input_data.get("file_path") or input_data.get("notebook_path", "")
            # Note: Edit/Update diff and stats are generated in tool_result stage,
            # not here. We just show the tool name and file path.
        elif name == "Bash":
            summary = input_data.get("command", "")
        elif name == "Wait":
            summary = input_data.get("summary", "")
        elif name == "Grep":
            summary = input_data.get("pattern", "")
        elif name == "Task":
            summary = input_data.get("description", "")
        elif name == "WebFetch":
            summary = input_data.get("url", "")
        elif name == "WebSearch":
            summary = input_data.get("query", "")
        elif name == "TodoWrite":
            todos = input_data.get("todos", [])
            if isinstance(todos, list):
                summary = f"{len(todos)} item(s)"
        elif name == "TodoRead":
            summary = ""
        elif name == "AskUserQuestion":
            questions = input_data.get("questions", [])
            if isinstance(questions, list) and questions:
                q = questions[0]
                if isinstance(q, dict):
                    summary = q.get("question", "")
        elif name == "ExitPlanMode":
            summary = ""
        elif name == "Skill":
            summary = input_data.get("skill", "")
        else:
            # Generic: show first string value
            for v in input_data.values():
                if isinstance(v, str) and v:
                    summary = v
                    break

        if summary:
            if len(summary) > cls._MAX_SUMMARY_LENGTH:
                summary = summary[: cls._MAX_SUMMARY_LENGTH] + "…"
            return f"**{name}**({summary})"
        return f"**{name}**"

    @staticmethod
    def extract_tool_result_text(content: list | Any) -> str:
        """Extract text from a tool_result content block."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    t = item.get("text", "")
                    if t:
                        parts.append(t)
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(parts)
        return ""

    @staticmethod
    def extract_tool_result_images(
        content: list | Any,
    ) -> list[tuple[str, bytes]] | None:
        """Extract base64-encoded images from a tool_result content block.

        Returns list of (media_type, raw_bytes) tuples, or None if no images found.
        """
        if not isinstance(content, list):
            return None
        images: list[tuple[str, bytes]] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "image":
                continue
            source = item.get("source")
            if not isinstance(source, dict) or source.get("type") != "base64":
                continue
            media_type = source.get("media_type", "image/png")
            data_str = source.get("data", "")
            if not data_str:
                continue
            try:
                raw_bytes = base64.b64decode(data_str)
                images.append((media_type, raw_bytes))
            except Exception:
                logger.debug("Failed to decode base64 image in tool_result")
        return images if images else None

    @classmethod
    def parse_message(cls, data: dict) -> ParsedMessage | None:
        """Parse a message entry from the JSONL data.

        Args:
            data: Parsed JSON dict from a JSONL line

        Returns:
            ParsedMessage or None if not a parseable message
        """
        msg_type = cls.get_message_type(data)

        if msg_type not in ("user", "assistant"):
            return None

        message = data.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content", "")

        if isinstance(content, list):
            text = cls.extract_text_only(content)
        else:
            text = str(content) if content else ""
        text = cls._RE_ANSI_ESCAPE.sub("", text)

        # Detect local command responses in user messages.
        # These are rendered as bot replies: "❯ /cmd\n  ⎿  output"
        if msg_type == "user" and text:
            stdout_match = cls._RE_LOCAL_STDOUT.search(text)
            if stdout_match:
                stdout = stdout_match.group(1).strip()
                cmd_match = cls._RE_COMMAND_NAME.search(text)
                cmd = cmd_match.group(1) if cmd_match else None
                return ParsedMessage(
                    message_type="local_command",
                    text=stdout,
                    tool_name=cmd,  # reuse field for command name
                )
            # Pure command invocation (no stdout) — carry command name
            cmd_match = cls._RE_COMMAND_NAME.search(text)
            if cmd_match:
                return ParsedMessage(
                    message_type="local_command_invoke",
                    text="",
                    tool_name=cmd_match.group(1),
                )

        return ParsedMessage(
            message_type=msg_type,
            text=text,
        )

    @staticmethod
    def get_timestamp(data: dict) -> str | None:
        """Extract timestamp from message data."""
        return data.get("timestamp")

    EXPANDABLE_QUOTE_START = "\x02EXPQUOTE_START\x02"
    EXPANDABLE_QUOTE_END = "\x02EXPQUOTE_END\x02"

    @classmethod
    def _format_expandable_quote(cls, text: str) -> str:
        """Format text as a Telegram expandable blockquote.

        Wraps text with sentinel markers. The actual MarkdownV2 formatting
        (> prefix, || suffix, escaping) is done in convert_markdown() after
        telegramify processes the surrounding content.
        """
        return f"{cls.EXPANDABLE_QUOTE_START}{text}{cls.EXPANDABLE_QUOTE_END}"

    @classmethod
    def _format_tool_result_text(cls, text: str, tool_name: str | None = None) -> str:
        """Format tool result text with statistics summary.

        Shows relevant statistics for each tool type, with expandable quote for full content.

        No truncation here — per project principles, truncation is handled
        only at the send layer (split_message / _render_expandable_quote).
        """
        if not text:
            return ""

        line_count = text.count("\n") + 1 if text else 0

        # Tool-specific statistics
        if tool_name == "Read":
            # Read: show line count instead of full content
            return f"  ⎿  Read {line_count} lines"

        elif tool_name == "Write":
            # Write: show lines written
            stats = f"  ⎿  Wrote {line_count} lines"
            return stats

        elif tool_name == "Bash":
            # Bash: show output line count
            if line_count > 0:
                stats = f"  ⎿  Output {line_count} lines"
                return stats + "\n" + cls._format_expandable_quote(text)
            return cls._format_expandable_quote(text)

        elif tool_name == "Grep":
            # Grep: show match count (count non-empty lines)
            matches = len([line for line in text.split("\n") if line.strip()])
            stats = f"  ⎿  Found {matches} matches"
            return stats + "\n" + cls._format_expandable_quote(text)

        elif tool_name == "Glob":
            # Glob: show file count
            files = len([line for line in text.split("\n") if line.strip()])
            stats = f"  ⎿  Found {files} files"
            return stats + "\n" + cls._format_expandable_quote(text)

        elif tool_name == "Task":
            # Task: show output length
            if line_count > 0:
                stats = f"  ⎿  Agent output {line_count} lines"
                return stats + "\n" + cls._format_expandable_quote(text)
            return cls._format_expandable_quote(text)

        elif tool_name == "WebFetch":
            # WebFetch: show content length
            char_count = len(text)
            stats = f"  ⎿  Fetched {char_count} characters"
            return stats + "\n" + cls._format_expandable_quote(text)

        elif tool_name == "WebSearch":
            # WebSearch: show results count (estimate by sections)
            results = text.count("\n\n") + 1 if text else 0
            stats = f"  ⎿  {results} search results"
            return stats + "\n" + cls._format_expandable_quote(text)

        # Default: expandable quote without stats
        return cls._format_expandable_quote(text)

    @classmethod
    def parse_entries(
        cls,
        entries: list[dict],
        pending_tools: dict[str, PendingToolInfo] | None = None,
    ) -> tuple[list[ParsedEntry], dict[str, PendingToolInfo]]:
        """Parse a list of JSONL entries into a flat list of display-ready messages.

        This is the shared core logic used by both get_recent_messages (history)
        and check_for_updates (monitor).

        Args:
            entries: List of parsed JSONL dicts (already filtered through parse_line)
            pending_tools: Optional carry-over pending tool_use state from a
                previous call (tool_use_id -> formatted summary). Used by the
                monitor to handle tool_use and tool_result arriving in separate
                poll cycles.

        Returns:
            Tuple of (parsed entries, remaining pending_tools state)
        """
        result: list[ParsedEntry] = []
        last_cmd_name: str | None = None
        current_source_offset = 0

        def append_result(entry: ParsedEntry) -> None:
            if current_source_offset and entry.source_offset <= 0:
                entry.source_offset = current_source_offset
            result.append(entry)

        # Pending tool_use blocks keyed by id
        _carry_over = pending_tools is not None
        if pending_tools is None:
            pending_tools = {}
        else:
            pending_tools = dict(pending_tools)  # don't mutate caller's dict

        for data in entries:
            raw_source_offset = data.get("_telegram_agent_bot_end_offset")
            current_source_offset = (
                raw_source_offset
                if isinstance(raw_source_offset, int) and raw_source_offset > 0
                else 0
            )
            msg_type = cls.get_message_type(data)
            if msg_type not in ("user", "assistant"):
                continue

            # Extract timestamp for this entry
            entry_timestamp = cls.get_timestamp(data)

            message = data.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content", "")
            if not isinstance(content, list):
                content = [{"type": "text", "text": str(content)}] if content else []

            parsed = cls.parse_message(data)

            # Handle local command messages first
            if parsed:
                if parsed.message_type == "local_command_invoke":
                    last_cmd_name = parsed.tool_name
                    continue
                if parsed.message_type == "local_command":
                    cmd = parsed.tool_name or last_cmd_name or ""
                    text = parsed.text
                    if cmd:
                        if "\n" in text:
                            formatted = f"❯ `{cmd}`\n```\n{text}\n```"
                        else:
                            formatted = f"❯ `{cmd}`\n`{text}`"
                    else:
                        if "\n" in text:
                            formatted = f"```\n{text}\n```"
                        else:
                            formatted = f"`{text}`"
                    append_result(
                        ParsedEntry(
                            role="assistant",
                            text=formatted,
                            content_type="local_command",
                            timestamp=entry_timestamp,
                        )
                    )
                    last_cmd_name = None
                    continue
            last_cmd_name = None

            if msg_type == "assistant":
                # Process content blocks
                has_text = False
                is_agent_error = data.get("agent_error") is True
                raw_error_code = data.get("agent_error_code")
                error_code = (
                    raw_error_code
                    if isinstance(raw_error_code, str) and raw_error_code
                    else None
                )
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type", "")

                    if btype == "text":
                        t = block.get("text", "").strip()
                        if t and t != cls._NO_CONTENT_PLACEHOLDER:
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=t,
                                    content_type=(
                                        "agent_error" if is_agent_error else "text"
                                    ),
                                    timestamp=entry_timestamp,
                                    error_code=error_code,
                                )
                            )
                            has_text = True

                    elif btype == "tool_use":
                        tool_id = block.get("id", "")
                        name = block.get("name", "unknown")
                        inp = block.get("input", {})
                        summary = cls.format_tool_use_summary(name, inp)
                        is_internal_tool = cls._is_internal_tool_name(name)
                        should_emit_tool = not is_internal_tool and (
                            name != "Bash" or config.show_bash_tool_calls
                        )

                        # ExitPlanMode: emit plan content as text before tool_use entry
                        if name == "ExitPlanMode" and isinstance(inp, dict):
                            plan = inp.get("plan", "")
                            if plan:
                                append_result(
                                    ParsedEntry(
                                        role="assistant",
                                        text=plan,
                                        content_type="text",
                                        timestamp=entry_timestamp,
                                    )
                                )
                        if tool_id:
                            # Store tool info for later tool_result formatting
                            # Edit tool needs input_data to generate diff in tool_result stage
                            input_data = (
                                inp if name in ("Edit", "NotebookEdit") else None
                            )
                            pending_tools[tool_id] = PendingToolInfo(
                                summary=summary,
                                tool_name=name,
                                input_data=input_data,
                            )
                            # Also emit tool_use entry with tool_name for immediate handling
                            if should_emit_tool:
                                append_result(
                                    ParsedEntry(
                                        role="assistant",
                                        text=summary,
                                        content_type="tool_use",
                                        tool_use_id=tool_id,
                                        timestamp=entry_timestamp,
                                        tool_name=name,
                                    )
                                )
                        elif should_emit_tool:
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=summary,
                                    content_type="tool_use",
                                    tool_use_id=tool_id or None,
                                    timestamp=entry_timestamp,
                                    tool_name=name,
                                )
                            )

                    elif btype == "thinking":
                        thinking_text = block.get("thinking", "")
                        if thinking_text:
                            quoted = cls._format_expandable_quote(thinking_text)
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=quoted,
                                    content_type="thinking",
                                    timestamp=entry_timestamp,
                                )
                            )
                        elif not has_text:
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text="(thinking)",
                                    content_type="thinking",
                                    timestamp=entry_timestamp,
                                )
                            )

            elif msg_type == "user":
                # Check for tool_result blocks and merge with pending tools
                user_text_parts: list[str] = []

                for block in content:
                    if not isinstance(block, dict):
                        if isinstance(block, str) and block.strip():
                            user_text_parts.append(block.strip())
                        continue
                    btype = block.get("type", "")

                    if btype == "tool_result":
                        tool_use_id = block.get("tool_use_id", "")
                        result_content = block.get("content", "")
                        result_text = cls.extract_tool_result_text(result_content)
                        result_images = cls.extract_tool_result_images(result_content)
                        is_error = block.get("is_error", False)
                        is_interrupted = result_text == cls._INTERRUPTED_TEXT
                        tool_info = pending_tools.pop(tool_use_id, None)
                        _tuid = tool_use_id or None

                        # Extract tool info from PendingToolInfo object
                        if tool_info is None:
                            tool_summary = None
                            tool_name = None
                            tool_input_data = None
                        else:
                            tool_summary = tool_info.summary
                            tool_name = tool_info.tool_name
                            tool_input_data = tool_info.input_data

                        if cls._is_internal_tool_name(tool_name):
                            continue

                        if tool_name == "Bash" and not config.show_bash_tool_calls:
                            continue

                        if not result_text and not result_images:
                            continue

                        if is_interrupted:
                            # Show interruption inline with tool summary
                            entry_text = tool_summary or ""
                            if entry_text:
                                entry_text += "\n⏹ Interrupted"
                            else:
                                entry_text = "⏹ Interrupted"
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=entry_text,
                                    content_type="tool_result",
                                    tool_use_id=_tuid,
                                    timestamp=entry_timestamp,
                                    tool_name=tool_name,
                                )
                            )
                        elif is_error:
                            # Show error in stats line
                            if tool_summary:
                                entry_text = tool_summary
                            else:
                                entry_text = "**Error**"
                            # Add error message in stats format
                            if result_text:
                                # Take first line of error as summary
                                error_summary = result_text.split("\n")[0]
                                if len(error_summary) > 100:
                                    error_summary = error_summary[:100] + "…"
                                entry_text += f"\n  ⎿  Error: {error_summary}"
                                # If multi-line error, add expandable quote
                                if "\n" in result_text:
                                    entry_text += "\n" + cls._format_expandable_quote(
                                        result_text
                                    )
                            else:
                                entry_text += "\n  ⎿  Error"
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=entry_text,
                                    content_type="tool_result",
                                    tool_use_id=_tuid,
                                    timestamp=entry_timestamp,
                                    tool_name=tool_name,
                                    image_data=result_images,
                                )
                            )
                        elif tool_summary:
                            entry_text = tool_summary
                            # For Edit tool, generate diff stats and expandable quote
                            if tool_name == "Edit" and tool_input_data and result_text:
                                old_s = tool_input_data.get("old_string", "")
                                new_s = tool_input_data.get("new_string", "")
                                if old_s and new_s:
                                    diff_text = cls._format_edit_diff(old_s, new_s)
                                    if diff_text:
                                        added = sum(
                                            1
                                            for line in diff_text.split("\n")
                                            if line.startswith("+")
                                            and not line.startswith("+++")
                                        )
                                        removed = sum(
                                            1
                                            for line in diff_text.split("\n")
                                            if line.startswith("-")
                                            and not line.startswith("---")
                                        )
                                        stats = f"  ⎿  Added {added} lines, removed {removed} lines"
                                        entry_text += (
                                            "\n"
                                            + stats
                                            + "\n"
                                            + cls._format_expandable_quote(diff_text)
                                        )
                            # For other tools, append formatted result text
                            elif (
                                result_text
                                and cls.EXPANDABLE_QUOTE_START not in tool_summary
                            ):
                                entry_text += "\n" + cls._format_tool_result_text(
                                    result_text, tool_name
                                )
                            append_result(
                                ParsedEntry(
                                    role="assistant",
                                    text=entry_text,
                                    content_type="tool_result",
                                    tool_use_id=_tuid,
                                    timestamp=entry_timestamp,
                                    tool_name=tool_name,
                                    image_data=result_images,
                                )
                            )
                        elif result_text or result_images:
                            # If the matching tool_use was already skipped or the
                            # monitor resumed after it, the output has no context.
                            # Do not send anonymous raw output as a persistent
                            # expandable quote in Telegram.
                            continue

                    elif btype == "text":
                        t = block.get("text", "").strip()
                        if t and not cls._RE_SYSTEM_TAGS.search(t):
                            user_text_parts.append(t)

                # Add user text if present (skip if message was only tool_results)
                if user_text_parts:
                    combined = "\n".join(user_text_parts)
                    # Skip if it looks like local command XML
                    if not cls._RE_LOCAL_STDOUT.search(
                        combined
                    ) and not cls._RE_COMMAND_NAME.search(combined):
                        append_result(
                            ParsedEntry(
                                role="user",
                                text=combined,
                                content_type="text",
                                timestamp=entry_timestamp,
                            )
                        )

        # Flush remaining pending tools at end.
        # In carry-over mode (monitor), keep them pending for the next call
        # without emitting entries. In one-shot mode (history), emit them.
        remaining_pending = dict(pending_tools)
        if not _carry_over:
            for tool_id, tool_info in pending_tools.items():
                if cls._is_internal_tool_name(tool_info.tool_name):
                    continue
                append_result(
                    ParsedEntry(
                        role="assistant",
                        text=tool_info.summary,
                        content_type="tool_use",
                        tool_use_id=tool_id,
                        tool_name=tool_info.tool_name,
                    )
                )

        # Strip whitespace
        for entry in result:
            entry.text = entry.text.strip()

        return result, remaining_pending
