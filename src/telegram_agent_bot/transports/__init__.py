"""Structured agent CLI transports (NDJSON stream-json & JSON-RPC stdio/ACP)."""

from .acp import JsonRpcError, JsonRpcStdioClient
from .base import (
    AgentEvent,
    AgentEventKind,
    StructuredTransport,
    event_to_new_message,
)
from .stream_json import StreamJsonTransport, parse_stream_json_line

__all__ = [
    "AgentEvent",
    "AgentEventKind",
    "JsonRpcError",
    "JsonRpcStdioClient",
    "StreamJsonTransport",
    "StructuredTransport",
    "event_to_new_message",
    "parse_stream_json_line",
]
