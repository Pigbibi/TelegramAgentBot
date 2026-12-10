"""Provider adapter protocol and registry for supported agent CLIs.

Each provider encapsulates CLI launch/resume flags, permission flag rules,
configuration lookups, and login command metadata so callers do not scatter
provider-specific ``if/elif`` branches across the codebase.
"""

from __future__ import annotations

from dataclasses import dataclass
import shlex
from typing import Any

from ..agent_profile import (
    AgentCapabilities,
    AgentProfile,
    PERMISSION_ASK,
    PERMISSION_FULL,
    agent_capabilities,
    normalize_agent_type,
)


@dataclass(frozen=True)
class AgentProvider:
    """Declarative + extensible runtime adapter for one supported agent CLI."""

    agent_type: str
    command_prefix: str
    permission_value_options: tuple[str, ...] = ()
    permission_boolean_options: tuple[str, ...] = ()
    full_permission_flag: str = ""
    ask_permission_args: str = ""
    effort_flag: str = ""
    effort_config_key: str = ""

    @property
    def capabilities(self) -> AgentCapabilities:
        return agent_capabilities(self.agent_type)

    def configured_command(self, cfg: Any) -> str:
        return self.capabilities.cli_default_command

    def configured_models(self, cfg: Any) -> tuple[str, ...]:
        del cfg
        return ()

    def effort_values(self, model: str, cfg: Any) -> tuple[str, ...]:
        del model, cfg
        return self.capabilities.default_efforts

    def default_effort(self, cfg: Any) -> str:
        del cfg
        return ""

    def default_permission(self, cfg: Any) -> str:
        del cfg
        return PERMISSION_ASK

    def strip_permission_options(self, command: str) -> str:
        """Remove configured permission flags before applying a topic profile."""
        if not self.permission_value_options and not self.permission_boolean_options:
            return command
        parts = shlex.split(command)
        cleaned: list[str] = []
        index = 0
        changed = False
        while index < len(parts):
            part = parts[index]
            if part in self.permission_value_options:
                changed = True
                index += 1
                if index < len(parts) and not parts[index].startswith("-"):
                    index += 1
                continue
            if part.startswith(
                tuple(f"{option}=" for option in self.permission_value_options)
            ):
                changed = True
                index += 1
                continue
            if part in self.permission_boolean_options:
                changed = True
                index += 1
                continue
            cleaned.append(part)
            index += 1
        return shlex.join(cleaned) if changed else command

    def apply_profile_flags(self, base_command: str, profile: AgentProfile) -> str:
        """Apply model, effort, and permission flags for one launch profile."""
        cmd = self.strip_permission_options(base_command)
        if profile.model:
            cmd = f"{cmd} --model {shlex.quote(profile.model)}"
        if profile.reasoning_effort:
            if self.effort_flag:
                cmd = (
                    f"{cmd} {self.effort_flag} {shlex.quote(profile.reasoning_effort)}"
                )
            elif self.effort_config_key:
                cmd = f'{cmd} -c {self.effort_config_key}="{profile.reasoning_effort}"'
        if profile.permission_mode == PERMISSION_ASK:
            cmd = cmd.strip()
            if self.ask_permission_args:
                cmd = f"{cmd} {self.ask_permission_args}"
        elif profile.permission_mode == PERMISSION_FULL and self.full_permission_flag:
            if self.full_permission_flag not in cmd.split():
                cmd = f"{cmd} {self.full_permission_flag}"
        return cmd

    def append_resume_args(self, cmd: str, resume_target: str) -> str:
        """Append the provider's native resume flag and quoted session ID."""
        return f"{cmd} {self.capabilities.resume_flag} {shlex.quote(resume_target)}"

    def login_command_name(self, action: str) -> str:
        return f"/{self.command_prefix}{action}"

    def login_args(self, executable: str) -> list[str]:
        return [executable, "login"]


_PROVIDERS: dict[str, AgentProvider] = {}


def register_provider(provider: AgentProvider) -> AgentProvider:
    """Register one AgentProvider by its canonical agent_type."""
    _PROVIDERS[provider.agent_type] = provider
    return provider


def get_provider(agent_type: str | None, default: str = "codex") -> AgentProvider:
    """Return the registered AgentProvider for a normalized agent_type."""
    normalized = normalize_agent_type(agent_type, default)
    provider = _PROVIDERS.get(normalized)
    if provider is None:
        raise KeyError(f"No provider registered for agent type: {normalized!r}")
    return provider


def all_providers() -> tuple[AgentProvider, ...]:
    """Return all registered AgentProviders in registration order."""
    return tuple(_PROVIDERS.values())
