"""Codex CLI provider adapter."""

from __future__ import annotations

from typing import Any

from ..agent_profile import AGENT_CODEX, DEFAULT_CODEX_EFFORTS, EFFORT_STANDARD
from .base import AgentProvider


class CodexProvider(AgentProvider):
    """Adapter for OpenAI Codex CLI."""

    def configured_command(self, cfg: Any) -> str:
        return getattr(cfg, "codex_cli_command", getattr(cfg, "codex_command", "codex"))

    def configured_models(self, cfg: Any) -> tuple[str, ...]:
        return tuple(getattr(cfg, "codex_models", ()))

    def effort_values(self, model: str, cfg: Any) -> tuple[str, ...]:
        model_efforts = getattr(cfg, "codex_model_efforts", {})
        return tuple(model_efforts.get(model, DEFAULT_CODEX_EFFORTS))

    def default_effort(self, cfg: Any) -> str:
        return str(getattr(cfg, "codex_reasoning_effort", EFFORT_STANDARD))

    def login_args(self, executable: str) -> list[str]:
        return [executable, "login", "--device-auth"]


CODEX_PROVIDER = CodexProvider(
    agent_type=AGENT_CODEX,
    command_prefix="codex",
    permission_value_options=("-s", "--sandbox", "-a", "--ask-for-approval"),
    permission_boolean_options=("--dangerously-bypass-approvals-and-sandbox",),
    full_permission_flag="--dangerously-bypass-approvals-and-sandbox",
    ask_permission_args="--sandbox workspace-write --ask-for-approval on-request",
    effort_config_key="model_reasoning_effort",
)
