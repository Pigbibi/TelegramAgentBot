"""Cursor Agent and Antigravity CLI provider adapters."""

from __future__ import annotations

from typing import Any

from ..agent_profile import (
    AGENT_ANTIGRAVITY,
    AGENT_CURSOR,
    EFFORT_STANDARD,
    PERMISSION_ASK,
)
from .base import AgentProvider


class CursorProvider(AgentProvider):
    """Adapter for Cursor Agent CLI (`agent`)."""

    def configured_command(self, cfg: Any) -> str:
        return str(getattr(cfg, "cursor_command", "agent"))

    def configured_models(self, cfg: Any) -> tuple[str, ...]:
        return tuple(getattr(cfg, "cursor_models", ()))

    def default_permission(self, cfg: Any) -> str:
        return str(getattr(cfg, "cursor_permission_mode", PERMISSION_ASK))


class AntigravityProvider(AgentProvider):
    """Adapter for Google Antigravity CLI (`agy`)."""

    def configured_command(self, cfg: Any) -> str:
        return str(getattr(cfg, "antigravity_command", "agy"))

    def configured_models(self, cfg: Any) -> tuple[str, ...]:
        return tuple(getattr(cfg, "antigravity_models", ()))

    def default_effort(self, cfg: Any) -> str:
        return str(getattr(cfg, "antigravity_reasoning_effort", EFFORT_STANDARD))

    def default_permission(self, cfg: Any) -> str:
        return str(getattr(cfg, "antigravity_permission_mode", PERMISSION_ASK))

    def login_args(self, executable: str) -> list[str]:
        return [executable, "login", "--device-auth"]


CURSOR_PROVIDER = CursorProvider(
    agent_type=AGENT_CURSOR,
    command_prefix="cursor",
    permission_boolean_options=("-f", "--force", "--yolo"),
    full_permission_flag="--force",
)

ANTIGRAVITY_PROVIDER = AntigravityProvider(
    agent_type=AGENT_ANTIGRAVITY,
    command_prefix="antigravity",
    permission_value_options=("--mode",),
    permission_boolean_options=("--dangerously-skip-permissions",),
    full_permission_flag="--dangerously-skip-permissions",
    effort_flag="--effort",
)
