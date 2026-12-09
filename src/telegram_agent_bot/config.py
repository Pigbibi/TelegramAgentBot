"""Application configuration — reads env vars and exposes a singleton.

Loads TELEGRAM_BOT_TOKEN, ALLOWED_USERS, tmux/Codex paths, and
monitoring intervals from environment variables (with .env support).
.env loading priority: local .env (cwd) > $TELEGRAM_AGENT_BOT_DIR/.env (default ~/.telegram-agent-bot).
The module-level `config` instance is imported by nearly every other module.

Key class: Config (singleton instantiated as `config`).
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .utils import app_dir
from .agent_profile import (
    AGENT_ANTIGRAVITY,
    AGENT_CLAUDE,
    AGENT_CLAUDE_OFFICIAL,
    AGENT_CODEX,
    AGENT_CURSOR,
    EFFORT_STANDARD,
    normalize_agent_type,
    normalize_effort,
)
from .output_mode import normalize_output_mode

logger = logging.getLogger(__name__)

# Env vars that must not leak to child processes (e.g. Codex/Claude via tmux)
SENSITIVE_ENV_VARS = {
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_USERS",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "DEEPSEEK_API_KEY",
    "AI_TRANSCRIPTION_OPENAI_API_KEY",
    "AI_TRANSCRIPTION_GOOGLE_API_KEY",
}


@dataclass(frozen=True)
class ProjectRoot:
    """Named project root shown before creating a new Codex session."""

    label: str
    path: Path


def _parse_project_roots(raw: str, fallback: Path) -> list[ProjectRoot]:
    """Parse TELEGRAM_AGENT_BOT_PROJECT_ROOTS as label=path pairs."""

    roots: list[ProjectRoot] = []
    seen_labels: set[str] = set()
    for item in raw.replace("\n", ",").split(","):
        entry = item.strip()
        if not entry:
            continue

        if "=" in entry:
            label, path_value = entry.split("=", 1)
        elif ":" in entry:
            label, path_value = entry.split(":", 1)
        else:
            path_value = entry
            label = Path(path_value).expanduser().name or path_value

        label = label.strip()
        path_value = path_value.strip()
        if not label or not path_value:
            continue

        base_label = label
        suffix = 2
        while label in seen_labels:
            label = f"{base_label}-{suffix}"
            suffix += 1
        seen_labels.add(label)
        roots.append(ProjectRoot(label=label, path=Path(path_value).expanduser()))

    return roots or [ProjectRoot(label="Default", path=fallback)]


def _permission_mode_env(name: str) -> str:
    value = os.getenv(name, "ask").strip().lower()
    return value if value in {"ask", "full"} else "ask"


class Config:
    """Application configuration loaded from environment variables."""

    def __init__(self) -> None:
        self.config_dir = app_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)

        # Load .env: local (cwd) takes priority over config_dir
        # load_dotenv default override=False means first-loaded wins
        local_env = Path(".env")
        global_env = self.config_dir / ".env"
        if local_env.is_file():
            load_dotenv(local_env)
            logger.debug("Loaded env from %s", local_env.resolve())
        if global_env.is_file():
            load_dotenv(global_env)
            logger.debug("Loaded env from %s", global_env)

        self.telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN") or ""
        if not self.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN environment variable is required")

        allowed_users_str = os.getenv("ALLOWED_USERS", "")
        if not allowed_users_str:
            raise ValueError("ALLOWED_USERS environment variable is required")
        try:
            self.allowed_users: set[int] = {
                int(uid.strip()) for uid in allowed_users_str.split(",") if uid.strip()
            }
        except ValueError as e:
            raise ValueError(
                f"ALLOWED_USERS contains non-numeric value: {e}. "
                "Expected comma-separated Telegram user IDs."
            ) from e

        # Agent type: "codex" (default), "claude", "cursor", or "antigravity". Controls which CLI is launched,
        # where transcripts are stored, and which update mechanism is used.
        raw_agent_type = os.getenv("TELEGRAM_AGENT_BOT_AGENT_TYPE", AGENT_CODEX)
        normalized_raw_agent_type = raw_agent_type.strip().lower().replace("-", "")
        self.agent_type = normalize_agent_type(normalized_raw_agent_type)
        if (normalized_raw_agent_type or AGENT_CODEX) not in (
            AGENT_CODEX,
            AGENT_CLAUDE,
            AGENT_CLAUDE_OFFICIAL,
            AGENT_CURSOR,
            AGENT_ANTIGRAVITY,
            "claudecode",
            "claudeapp",
            "claudesubscription",
            "cursoragent",
            "cursorcli",
            "agy",
            "antigravitycli",
            "googleantigravity",
        ):
            logger.warning(
                "Unknown agent_type %r, falling back to 'codex'",
                raw_agent_type,
            )
            self.agent_type = AGENT_CODEX
        self.agent_type_display = {
            AGENT_CODEX: "Codex",
            AGENT_CLAUDE: "Claude Code API",
            AGENT_CLAUDE_OFFICIAL: "Claude Code Official Subscription",
            AGENT_CURSOR: "Cursor Agent",
            AGENT_ANTIGRAVITY: "Antigravity",
        }[self.agent_type]

        # Tmux session name/socket and window naming
        self.tmux_socket_name = os.getenv("TELEGRAM_AGENT_BOT_TMUX_SOCKET_NAME") or None
        configured_tmux_socket_path = os.getenv(
            "TELEGRAM_AGENT_BOT_TMUX_SOCKET_PATH", ""
        ).strip()
        self.tmux_socket_path_is_derived = bool(
            self.tmux_socket_name and not configured_tmux_socket_path
        )
        if configured_tmux_socket_path:
            self.tmux_socket_path: Path | None = Path(
                configured_tmux_socket_path
            ).expanduser()
        elif self.tmux_socket_name:
            # Named tmux sockets normally live under /tmp and can be unlinked by
            # host cleanup while the server and its panes are still alive. Keep
            # bot-owned named sockets in the durable application directory.
            self.tmux_socket_path = self.config_dir / "tmux" / self.tmux_socket_name
        else:
            # Preserve the shared default tmux server when no private socket was
            # configured. Moving that socket could also move unrelated sessions.
            self.tmux_socket_path = None
        self.tmux_session_name = os.getenv(
            "TELEGRAM_AGENT_BOT_TMUX_SESSION_NAME", "telegram-agent-bot"
        )
        self.tmux_main_window_name = "__main__"

        # Keep codex_command as the legacy global-mode value. The explicit
        # codex_cli_command lets mixed per-topic mode launch Codex even when
        # the global default is Claude Code.
        self.codex_cli_command = os.getenv("TELEGRAM_AGENT_BOT_CODEX_COMMAND", "codex")
        _default_command = (
            "claude"
            if self.agent_type in {AGENT_CLAUDE, AGENT_CLAUDE_OFFICIAL}
            else "codex"
        )
        self.codex_command = os.getenv(
            "TELEGRAM_AGENT_BOT_CODEX_COMMAND", _default_command
        )
        self.codex_model = os.getenv(
            "TELEGRAM_AGENT_BOT_CODEX_MODEL", "gpt-5.4-mini"
        ).strip()
        self.codex_model_auto = self.codex_model.lower() == "auto"
        if self.codex_model_auto:
            # Resolve from the account's model catalog before showing the picker.
            # On initial discovery failure, omit --model and let Codex choose.
            self.codex_model = ""
        self.claude_command = os.getenv("TELEGRAM_AGENT_BOT_CLAUDE_COMMAND", "claude")
        self.cursor_command = os.getenv("TELEGRAM_AGENT_BOT_CURSOR_COMMAND", "agent")
        self.antigravity_command = os.getenv(
            "TELEGRAM_AGENT_BOT_ANTIGRAVITY_COMMAND", "agy"
        )
        self.claude_default_permission_mode = _permission_mode_env(
            "TELEGRAM_AGENT_BOT_CLAUDE_DEFAULT_PERMISSION_MODE"
        )
        self.cursor_permission_mode = _permission_mode_env(
            "TELEGRAM_AGENT_BOT_CURSOR_PERMISSION_MODE"
        )
        self.antigravity_permission_mode = _permission_mode_env(
            "TELEGRAM_AGENT_BOT_ANTIGRAVITY_PERMISSION_MODE"
        )
        self.antigravity_model = os.getenv(
            "TELEGRAM_AGENT_BOT_ANTIGRAVITY_MODEL", ""
        ).strip()
        self.claude_model = os.getenv(
            "TELEGRAM_AGENT_BOT_CLAUDE_MODEL", "deepseek-v4-flash"
        ).strip()
        claude_env_file = os.getenv("TELEGRAM_AGENT_BOT_CLAUDE_ENV_FILE", "")
        self.claude_env_file = (
            Path(claude_env_file).expanduser()
            if claude_env_file
            else self.config_dir / "claude.env"
        )
        self.codex_reasoning_effort = normalize_effort(
            os.getenv("TELEGRAM_AGENT_BOT_CODEX_REASONING_EFFORT", EFFORT_STANDARD)
        )
        self.claude_reasoning_effort = normalize_effort(
            os.getenv("TELEGRAM_AGENT_BOT_CLAUDE_REASONING_EFFORT", "high")
        )
        self.antigravity_reasoning_effort = normalize_effort(
            os.getenv(
                "TELEGRAM_AGENT_BOT_ANTIGRAVITY_REASONING_EFFORT", EFFORT_STANDARD
            )
        )
        self.model_discovery_enabled = os.getenv(
            "TELEGRAM_AGENT_BOT_MODEL_DISCOVERY", "true"
        ).strip().lower() not in {"0", "false", "no", "off"}
        self.codex_models_raw = os.getenv("TELEGRAM_AGENT_BOT_CODEX_MODELS", "")
        self.claude_models_raw = os.getenv("TELEGRAM_AGENT_BOT_CLAUDE_MODELS", "")
        self.cursor_models_raw = os.getenv("TELEGRAM_AGENT_BOT_CURSOR_MODELS", "")
        self.antigravity_models_raw = os.getenv(
            "TELEGRAM_AGENT_BOT_ANTIGRAVITY_MODELS", ""
        )
        self.codex_models = self._parse_models(self.codex_models_raw, self.codex_model)
        self.codex_model_efforts: dict[str, tuple[str, ...]] = {}
        self.codex_model_default_efforts: dict[str, str] = {}
        self.claude_models = self._parse_models(
            self.claude_models_raw, self.claude_model
        )
        self.cursor_models = self._parse_models(self.cursor_models_raw, "")
        self.antigravity_models = self._parse_models(
            self.antigravity_models_raw, self.antigravity_model
        )
        self.codex_bypass_hook_trust = (
            os.getenv("TELEGRAM_AGENT_BOT_CODEX_BYPASS_HOOK_TRUST", "").lower()
            == "true"
        )

        # Agent backend selection. The default backend keeps the current
        # single-machine tmux behavior. Optional plugins can register additional
        # backends, for example a center-bot plus remote agent-node backend.
        self.agent_backend = (
            os.getenv("TELEGRAM_AGENT_BOT_BACKEND", "local").strip().lower() or "local"
        )
        backend_plugins = os.getenv(
            "TELEGRAM_AGENT_BOT_BACKEND_PLUGINS",
            os.getenv("TELEGRAM_AGENT_BOT_BACKEND_PLUGIN", ""),
        )
        self.backend_plugins = tuple(
            item.strip()
            for item in backend_plugins.replace("\n", ",").split(",")
            if item.strip()
        )

        # All state files live under config_dir
        self.state_file = self.config_dir / "state.json"
        self.session_map_file = self.config_dir / "session_map.json"
        self.monitor_state_file = self.config_dir / "monitor_state.json"

        # Transcript/session monitoring configuration.
        # Priority: explicit TELEGRAM_CODEX_BOT path >
        #   CODEX_HOME (codex) > default per agent_type.
        #
        # Default: ~/.codex for codex, ~/.claude/projects for claude.
        custom_projects_path = os.getenv("TELEGRAM_AGENT_BOT_CODEX_PROJECTS_PATH")
        codex_home = os.getenv("CODEX_HOME")

        if custom_projects_path:
            self.codex_projects_path = Path(custom_projects_path)
        elif self.agent_type in {AGENT_CLAUDE, AGENT_CLAUDE_OFFICIAL}:
            self.codex_projects_path = Path.home() / ".claude" / "projects"
        elif self.agent_type == AGENT_ANTIGRAVITY:
            self.codex_projects_path = Path.home() / ".gemini" / "antigravity" / "brain"
        elif codex_home:
            self.codex_projects_path = Path(codex_home)
        else:
            self.codex_projects_path = Path.home() / ".codex"

        default_projects_path = os.getenv("TELEGRAM_AGENT_BOT_DEFAULT_PROJECTS_PATH")
        self.default_projects_path = (
            Path(default_projects_path).expanduser()
            if default_projects_path
            else Path.home() / "Projects"
        )
        project_roots = os.getenv("TELEGRAM_AGENT_BOT_PROJECT_ROOTS", "")
        self.project_roots_configured = bool(project_roots.strip())
        self.project_roots = _parse_project_roots(
            project_roots,
            self.default_projects_path,
        )

        self.monitor_poll_interval = float(
            os.getenv("TELEGRAM_AGENT_BOT_MONITOR_POLL_INTERVAL", "2.0")
        )
        self.status_poll_interval = float(
            os.getenv("TELEGRAM_AGENT_BOT_STATUS_POLL_INTERVAL", "1.0")
        )
        self.status_repost_interval = max(
            0.0,
            float(os.getenv("TELEGRAM_AGENT_BOT_STATUS_REPOST_INTERVAL", "0")),
        )
        self.agent_input_queue_max_size = max(
            1,
            int(os.getenv("TELEGRAM_AGENT_BOT_AGENT_INPUT_QUEUE_MAX_SIZE", "20")),
        )
        self.agent_input_queue_max_wait_seconds = max(
            0.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_AGENT_INPUT_QUEUE_MAX_WAIT_SECONDS",
                    "0",
                )
            ),
        )
        self.transcript_confirm_timeout_seconds = max(
            5.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_TRANSCRIPT_CONFIRM_TIMEOUT_SECONDS",
                    "15",
                )
            ),
        )
        self.agent_startup_timeout_seconds = max(
            30.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_AGENT_STARTUP_TIMEOUT_SECONDS",
                    "180",
                )
            ),
        )
        self.telegram_max_concurrent_updates = max(
            1,
            int(os.getenv("TELEGRAM_AGENT_BOT_MAX_CONCURRENT_UPDATES", "4")),
        )
        self.agent_max_active_turns = max(
            0,
            int(os.getenv("TELEGRAM_AGENT_BOT_MAX_ACTIVE_TURNS", "2")),
        )
        self.idle_session_timeout_seconds = max(
            0.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_IDLE_SESSION_TIMEOUT_SECONDS",
                    "1800",
                )
            ),
        )
        self.health_alerts_enabled = os.getenv(
            "TELEGRAM_AGENT_BOT_HEALTH_ALERTS_ENABLED",
            "true",
        ).strip().lower() not in {"0", "false", "no", "off"}
        health_notification_language = (
            os.getenv(
                "TELEGRAM_AGENT_BOT_HEALTH_NOTIFICATION_LANGUAGE",
                "en",
            )
            .strip()
            .lower()
        )
        if health_notification_language not in {"en", "zh"}:
            logger.warning(
                "Unsupported health notification language %r; using English",
                health_notification_language,
            )
            health_notification_language = "en"
        self.health_notification_language = health_notification_language
        self.health_check_interval_seconds = max(
            30.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_CHECK_INTERVAL_SECONDS",
                    "60",
                )
            ),
        )
        self.health_alert_cooldown_seconds = max(
            300.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_ALERT_COOLDOWN_SECONDS",
                    "86400",
                )
            ),
        )
        self.health_recovery_stable_seconds = max(
            0.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_RECOVERY_STABLE_SECONDS",
                    "1800",
                )
            ),
        )
        self.health_memory_available_mb = max(
            64.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_MEMORY_AVAILABLE_MB",
                    "256",
                )
            ),
        )
        self.health_swap_used_percent = min(
            100.0,
            max(
                1.0,
                float(
                    os.getenv(
                        "TELEGRAM_AGENT_BOT_HEALTH_SWAP_USED_PERCENT",
                        "75",
                    )
                ),
            ),
        )
        self.health_disk_used_percent = min(
            100.0,
            max(
                1.0,
                float(
                    os.getenv(
                        "TELEGRAM_AGENT_BOT_HEALTH_DISK_USED_PERCENT",
                        "85",
                    )
                ),
            ),
        )
        self.health_disk_recover_percent = min(
            self.health_disk_used_percent,
            min(
                100.0,
                max(
                    1.0,
                    float(
                        os.getenv(
                            "TELEGRAM_AGENT_BOT_HEALTH_DISK_RECOVER_PERCENT",
                            "80",
                        )
                    ),
                ),
            ),
        )
        self.health_disk_min_free_gb = max(
            0.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_DISK_MIN_FREE_GB",
                    "6",
                )
            ),
        )
        self.health_queue_oldest_seconds = max(
            60.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_QUEUE_OLDEST_SECONDS",
                    "3600",
                )
            ),
        )
        self.health_transcript_lag_seconds = max(
            30.0,
            float(
                os.getenv(
                    "TELEGRAM_AGENT_BOT_HEALTH_TRANSCRIPT_LAG_SECONDS",
                    "300",
                )
            ),
        )

        # Display user messages in history and real-time notifications
        # When True, user messages are shown with a 👤 prefix
        self.show_user_messages = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_USER_MESSAGES", "true").lower()
            != "false"
        )

        # Show Codex intermediary commentary updates in Telegram
        # When False, only final answers and non-commentary assistant output are sent
        self.show_commentary_messages = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_COMMENTARY_MESSAGES", "false").lower()
            == "true"
        )

        # Show tool call notifications (tool_use/tool_result) in Telegram
        # When False, only text responses, thinking, and interactive prompts are sent
        self.show_tool_calls = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_TOOL_CALLS", "true").lower() != "false"
        )

        # Per-topic output visibility. Clean mode is the safe default; Trace
        # mode may show public tool summaries when explicitly selected.
        self.output_mode_default = normalize_output_mode(
            os.getenv("TELEGRAM_AGENT_BOT_OUTPUT_MODE", "clean")
        )

        # Show Bash command and output notifications while keeping other tools visible
        self.show_bash_tool_calls = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_BASH_TOOL_CALLS", "true").lower()
            != "false"
        )

        # Show Codex sessions created outside telegram-agent-bot in the Telegram resume picker.
        # Keep this opt-in so local VSCode/CLI history does not clutter Telegram.
        self.show_external_resume_sessions = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_EXTERNAL_RESUME_SESSIONS", "").lower()
            == "true"
        )

        # Automatic multi-account failover is opt-in. Manual account
        # switching remains available via Telegram commands. The default only
        # reports usage/auth errors instead of rotating accounts automatically.
        self.enable_account_rotation = (
            os.getenv("TELEGRAM_AGENT_BOT_ENABLE_ACCOUNT_ROTATION", "").lower()
            == "true"
        )

        # Show hidden (dot) directories in directory browser
        self.show_hidden_dirs = (
            os.getenv("TELEGRAM_AGENT_BOT_SHOW_HIDDEN_DIRS", "").lower() == "true"
        )

        # ── Voice transcription providers ──────────────────────────────────
        self.transcription_max_duration_seconds = int(
            os.getenv("AI_TRANSCRIPTION_MAX_DURATION_SECONDS", "120")
        )
        if self.transcription_max_duration_seconds <= 0:
            raise ValueError("AI_TRANSCRIPTION_MAX_DURATION_SECONDS must be positive")
        # Comma-separated provider IDs tried in order. First successful
        # transcription wins; on failure the next provider is attempted.
        # Supported providers: openai, google
        transcription_providers_raw = os.getenv("AI_TRANSCRIPTION_PROVIDERS", "openai")
        self.transcription_providers = tuple(
            p.strip().lower()
            for p in transcription_providers_raw.split(",")
            if p.strip()
        ) or ("openai",)

        # OpenAI-compatible provider (OpenAI, Groq, Azure, etc.)
        self.transcription_openai_api_key: str = os.getenv(
            "AI_TRANSCRIPTION_OPENAI_API_KEY", ""
        )
        self.transcription_openai_base_url: str = os.getenv(
            "AI_TRANSCRIPTION_OPENAI_BASE_URL", "https://api.openai.com/v1"
        )
        self.transcription_openai_model: str = os.getenv(
            "AI_TRANSCRIPTION_OPENAI_MODEL", "gpt-4o-transcribe"
        )

        # Google Gemini provider
        self.transcription_google_api_key: str = os.getenv(
            "AI_TRANSCRIPTION_GOOGLE_API_KEY", ""
        )
        self.transcription_google_model: str = os.getenv(
            "AI_TRANSCRIPTION_GOOGLE_MODEL", "gemini-flash-lite-latest"
        )

        # Scrub sensitive vars from os.environ so child processes never inherit them.
        # Values are already captured in Config attributes above.
        for var in SENSITIVE_ENV_VARS:
            os.environ.pop(var, None)

        logger.debug(
            "Config initialized: dir=%s, token=%s..., allowed_users=%d, "
            "tmux_socket=%s, tmux_session=%s, agent_type=%s, "
            "codex_command=%s, codex_projects_path=%s, "
            "default_projects_path=%s, project_roots=%d, backend=%s",
            self.config_dir,
            self.telegram_bot_token[:8],
            len(self.allowed_users),
            self.tmux_socket_name,
            self.tmux_session_name,
            self.agent_type,
            self.codex_command,
            self.codex_projects_path,
            self.default_projects_path,
            len(self.project_roots),
            self.agent_backend,
        )

    def is_user_allowed(self, user_id: int) -> bool:
        """Check if a user is in the allowed list."""
        return user_id in self.allowed_users

    @staticmethod
    def _parse_models(raw: str, configured_model: str) -> tuple[str, ...]:
        if raw.strip().lower() == "auto":
            raw = ""
        models = [
            item.strip() for item in raw.replace("\n", ",").split(",") if item.strip()
        ]
        if configured_model and configured_model not in models:
            models.insert(0, configured_model)
        return tuple(dict.fromkeys(models))


config = Config()
