"""Built-in agent provider registry."""

from __future__ import annotations

from .base import AgentProvider, all_providers, get_provider, register_provider
from .claude import CLAUDE_API_PROVIDER, CLAUDE_OFFICIAL_PROVIDER, ClaudeProvider
from .codex import CODEX_PROVIDER, CodexProvider
from .other import (
    ANTIGRAVITY_PROVIDER,
    CURSOR_PROVIDER,
    AntigravityProvider,
    CursorProvider,
)

for _provider in (
    CODEX_PROVIDER,
    CLAUDE_API_PROVIDER,
    CLAUDE_OFFICIAL_PROVIDER,
    CURSOR_PROVIDER,
    ANTIGRAVITY_PROVIDER,
):
    register_provider(_provider)

__all__ = [
    "ANTIGRAVITY_PROVIDER",
    "AgentProvider",
    "CLAUDE_API_PROVIDER",
    "CLAUDE_OFFICIAL_PROVIDER",
    "CODEX_PROVIDER",
    "CURSOR_PROVIDER",
    "AntigravityProvider",
    "ClaudeProvider",
    "CodexProvider",
    "CursorProvider",
    "all_providers",
    "get_provider",
    "register_provider",
]
