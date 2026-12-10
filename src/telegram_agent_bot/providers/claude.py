"""Claude Code CLI provider adapters (API and Official Subscription)."""

from __future__ import annotations

from typing import Any

from ..agent_profile import (
    AGENT_CLAUDE,
    AGENT_CLAUDE_OFFICIAL,
    EFFORT_DEEP,
    PERMISSION_ASK,
)
from .base import AgentProvider


class ClaudeProvider(AgentProvider):
    """Adapter for Claude Code CLI (API or official subscription)."""

    def configured_command(self, cfg: Any) -> str:
        return str(getattr(cfg, "claude_command", "claude"))

    def configured_models(self, cfg: Any) -> tuple[str, ...]:
        if not self.capabilities.supports_model_selection:
            return ()
        return tuple(getattr(cfg, "claude_models", ()))

    def default_effort(self, cfg: Any) -> str:
        return str(getattr(cfg, "claude_reasoning_effort", EFFORT_DEEP))

    def default_permission(self, cfg: Any) -> str:
        return str(getattr(cfg, "claude_default_permission_mode", PERMISSION_ASK))

    def login_args(self, executable: str) -> list[str]:
        return [executable, "auth", "login"]


CLAUDE_API_PROVIDER = ClaudeProvider(
    agent_type=AGENT_CLAUDE,
    command_prefix="claude",
    permission_value_options=("--permission-mode",),
    permission_boolean_options=(
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
    ),
    full_permission_flag="--dangerously-skip-permissions",
    ask_permission_args="--permission-mode default",
    effort_flag="--effort",
)

CLAUDE_OFFICIAL_PROVIDER = ClaudeProvider(
    agent_type=AGENT_CLAUDE_OFFICIAL,
    command_prefix="claude",
    permission_value_options=("--permission-mode",),
    permission_boolean_options=(
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
    ),
    full_permission_flag="--dangerously-skip-permissions",
    ask_permission_args="--permission-mode default",
    effort_flag="--effort",
)
