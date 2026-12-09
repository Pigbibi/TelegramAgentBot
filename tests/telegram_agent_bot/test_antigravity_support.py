"""Tests for Antigravity (agy) agent backend support."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from telegram_agent_bot import profile_helpers
from telegram_agent_bot.agent_profile import (
    AGENT_ANTIGRAVITY,
    DEFAULT_ANTIGRAVITY_EFFORTS,
    PERMISSION_ASK,
    PERMISSION_FULL,
    AgentProfile,
    agent_capabilities,
    agent_display_name,
    normalize_agent_type,
)
from telegram_agent_bot.browser_routing import adapt_forward_command_for_agent
from telegram_agent_bot.config import Config
from telegram_agent_bot.handlers.callback_data import (
    CB_ASK_ENTER,
    CB_ASK_ESC,
    CB_PROFILE_BACK,
    CB_PROFILE_CONFIRM,
    CB_PROFILE_MODEL,
    CB_PROFILE_REPEAT,
)
from telegram_agent_bot.handlers.callback_router import (
    CallbackContext,
    handle_profile_back,
    handle_profile_confirm,
    handle_profile_model,
    handle_profile_repeat,
)
from telegram_agent_bot.handlers.directory_browser import (
    CB_PROFILE_AGENT,
    LAST_PROFILE_KEY,
    PROFILE_AGENT_KEY,
    PROFILE_EFFORT_KEY,
    PROFILE_FAST_MODE_KEY,
    PROFILE_MODEL_KEY,
    PROFILE_PERMISSION_MODE_KEY,
    build_agent_picker,
    build_profile_picker,
)
from telegram_agent_bot.handlers.interactive_ui import _build_interactive_keyboard
from telegram_agent_bot.model_catalog import _parse_antigravity_models_output
from telegram_agent_bot.session_monitor import SessionMonitor
from telegram_agent_bot.terminal_parser import is_interactive_ui
from telegram_agent_bot.tmux_manager import TmuxManager, _agent_command_for_launch
from telegram_agent_bot.transcript_parser import TranscriptParser
from telegram_agent_bot.transcript_reader import (
    find_antigravity_session_file,
    find_session_file,
    read_antigravity_conversation_cwd,
)


def test_antigravity_profile_normalization_and_capabilities() -> None:
    for alias in ("antigravity", "agy", "antigravity-cli", "google-antigravity"):
        assert normalize_agent_type(alias) == AGENT_ANTIGRAVITY

    assert agent_display_name(AGENT_ANTIGRAVITY) == "Antigravity"
    caps = agent_capabilities(AGENT_ANTIGRAVITY)
    assert caps.supports_model_selection is True
    assert caps.supports_fast_mode is False
    assert caps.supports_native_steer is True
    assert caps.supports_native_queue is True
    assert caps.supports_account_snapshots is False
    assert caps.plugin_command == "plugin"
    assert adapt_forward_command_for_agent("/plugins", AGENT_ANTIGRAVITY) == "/plugin"


def test_antigravity_config_env_and_default_projects_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TELEGRAM_AGENT_BOT_CODEX_PROJECTS_PATH", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN", "test:0000000000:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    )
    monkeypatch.setenv("ALLOWED_USERS", "12345")
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_AGENT_TYPE", "agy")
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_ANTIGRAVITY_COMMAND", "/usr/local/bin/agy")
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_ANTIGRAVITY_MODEL", "gemini-4-neon")
    monkeypatch.setenv(
        "TELEGRAM_AGENT_BOT_ANTIGRAVITY_MODELS", "gemini-4-neon,gemini-4-pro"
    )
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_ANTIGRAVITY_REASONING_EFFORT", "high")
    monkeypatch.setenv("TELEGRAM_AGENT_BOT_ANTIGRAVITY_PERMISSION_MODE", "full")

    cfg = Config()
    assert cfg.agent_type == AGENT_ANTIGRAVITY
    assert cfg.agent_type_display == "Antigravity"
    assert cfg.antigravity_command == "/usr/local/bin/agy"
    assert cfg.antigravity_model == "gemini-4-neon"
    assert cfg.antigravity_models == ("gemini-4-neon", "gemini-4-pro")
    assert cfg.antigravity_reasoning_effort == "high"
    assert cfg.antigravity_permission_mode == "full"
    assert cfg.codex_projects_path == Path.home() / ".gemini" / "antigravity" / "brain"


def test_antigravity_profile_helpers() -> None:
    cfg = SimpleNamespace(
        agent_type=AGENT_ANTIGRAVITY,
        antigravity_models=("gemini-4-neon", "gemini-4-pro"),
        antigravity_reasoning_effort="high",
        antigravity_permission_mode="full",
        codex_models=(),
        claude_models=(),
        cursor_models=(),
        codex_model_efforts={},
        codex_model_default_efforts={},
        codex_reasoning_effort="medium",
        claude_reasoning_effort="high",
        claude_default_permission_mode="ask",
        cursor_permission_mode="ask",
    )
    assert profile_helpers.profile_models(AGENT_ANTIGRAVITY, cfg=cfg) == (
        "gemini-4-neon",
        "gemini-4-pro",
    )
    assert (
        profile_helpers.profile_effort_values(
            AGENT_ANTIGRAVITY, "gemini-4-neon", cfg=cfg
        )
        == DEFAULT_ANTIGRAVITY_EFFORTS
    )
    assert (
        profile_helpers.default_profile_permission(AGENT_ANTIGRAVITY, cfg=cfg) == "full"
    )

    profile = profile_helpers.profile_from_context(
        {
            PROFILE_AGENT_KEY: AGENT_ANTIGRAVITY,
            PROFILE_MODEL_KEY: "gemini-4-neon",
            PROFILE_EFFORT_KEY: "max",
            PROFILE_PERMISSION_MODE_KEY: "ask",
        },
        cfg=cfg,
    )
    assert profile.agent_type == AGENT_ANTIGRAVITY
    assert profile.model == "gemini-4-neon"
    assert profile.reasoning_effort == "max"
    assert profile.permission_mode == PERMISSION_ASK


def test_antigravity_launch_command_and_resume(tmp_path: Path) -> None:
    full_profile = AgentProfile(
        agent_type=AGENT_ANTIGRAVITY,
        model="gemini-4-neon",
        reasoning_effort="high",
        permission_mode=PERMISSION_FULL,
    )
    cmd = _agent_command_for_launch(full_profile, command_override="agy --mode plan")
    assert (
        cmd == "agy --model gemini-4-neon --effort high --dangerously-skip-permissions"
    )

    ask_profile = AgentProfile(
        agent_type=AGENT_ANTIGRAVITY,
        model="gemini-4-neon",
        reasoning_effort="medium",
        permission_mode=PERMISSION_ASK,
    )
    ask_cmd = _agent_command_for_launch(
        ask_profile,
        command_override="agy --dangerously-skip-permissions",
    )
    assert ask_cmd == "agy --model gemini-4-neon --effort medium"


async def test_antigravity_create_window_uses_conversation_flag(tmp_path: Path) -> None:
    manager = TmuxManager()
    mock_pane = MagicMock()
    mock_window = MagicMock()
    mock_window.window_id = "@9"
    mock_window.active_pane = mock_pane
    mock_session = MagicMock()
    mock_session.new_window.return_value = mock_window

    with (
        patch.object(manager, "find_window_by_name", AsyncMock(return_value=None)),
        patch.object(manager, "get_or_create_session", return_value=mock_session),
    ):
        ok, _msg, _wname, wid = await manager.create_window(
            work_dir=str(tmp_path),
            start_codex=True,
            resume_session_id="conv-1234",
            agent_type=AGENT_ANTIGRAVITY,
            model="gemini-4-neon",
            reasoning_effort="high",
            permission_mode=PERMISSION_ASK,
        )

    assert ok is True
    assert wid == "@9"
    sent_cmd = mock_pane.send_keys.call_args.args[0]
    assert "--conversation conv-1234" in sent_cmd
    assert "--model gemini-4-neon" in sent_cmd
    assert "--effort high" in sent_cmd


def test_antigravity_picker_ui_includes_agent_and_reasoning_without_fast_mode() -> None:
    _text, agent_markup = build_agent_picker()
    callbacks = [
        btn.callback_data for row in agent_markup.inline_keyboard for btn in row
    ]
    assert f"{CB_PROFILE_AGENT}{AGENT_ANTIGRAVITY}" in callbacks

    profile = AgentProfile(
        agent_type=AGENT_ANTIGRAVITY,
        model="gemini-4-neon",
        reasoning_effort="high",
        permission_mode=PERMISSION_ASK,
    )
    text, profile_markup = build_profile_picker(profile, ("gemini-4-neon",))
    assert "Antigravity settings" in text
    assert "Reasoning: `Deep`" in text
    assert "Fast mode:" not in text
    button_texts = [btn.text for row in profile_markup.inline_keyboard for btn in row]
    assert any("Deep" in label for label in button_texts)
    assert not any("Fast:" in label for label in button_texts)


def test_antigravity_model_output_parser() -> None:
    assert _parse_antigravity_models_output(
        json.dumps({"data": [{"id": "gemini-4-neon"}, {"id": "gemini-4-pro"}]})
    ) == ["gemini-4-neon", "gemini-4-pro"]

    plain = """
    Available models:
    * gemini-4-neon   default
    - claude-sonnet-4
    """
    assert _parse_antigravity_models_output(plain) == [
        "gemini-4-neon",
        "claude-sonnet-4",
    ]


def test_antigravity_transcript_parser() -> None:
    user_line = json.dumps(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-10T00:00:00Z",
            "content": "<USER_REQUEST>\nFix the bug\n</USER_REQUEST>\n<ADDITIONAL_METADATA>...</ADDITIONAL_METADATA>",
        }
    )
    parsed_user = TranscriptParser.parse_line(user_line)
    assert parsed_user is not None
    assert parsed_user["type"] == "user"
    msg_user = TranscriptParser.parse_message(parsed_user)
    assert msg_user is not None
    assert msg_user.text == "Fix the bug"

    assistant_line = json.dumps(
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T00:00:05Z",
            "thinking": "Analyzing root cause",
            "content": "I fixed the bug in `app.py`.",
        }
    )
    parsed_assistant = TranscriptParser.parse_line(assistant_line)
    assert parsed_assistant is not None
    assert parsed_assistant["type"] == "assistant"
    blocks = parsed_assistant["message"]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "Analyzing root cause"}
    assert blocks[1] == {"type": "text", "text": "I fixed the bug in `app.py`."}


def _write_antigravity_summaries_db(
    db_path: Path,
    rows: list[tuple[str, str, str, int]],
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            workspace_uris TEXT NOT NULL,
            parent_conversation_id TEXT NOT NULL DEFAULT '',
            nesting_depth INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_antigravity_transcript_reader_and_db_cwd(tmp_path: Path) -> None:
    brain_root = tmp_path / "brain"
    conv_id = "11111111-2222-3333-4444-555555555555"
    transcript = (
        brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n", encoding="utf-8")

    project_dir = tmp_path / "my-project"
    project_dir.mkdir()
    _write_antigravity_summaries_db(
        tmp_path / "conversation_summaries.db",
        [
            (conv_id, f"file://{project_dir}", "", 0),
            ("sub-conv", f"file://{project_dir}", conv_id, 1),
        ],
    )

    assert (
        find_antigravity_session_file(conv_id, brain_roots=(brain_root,)) == transcript
    )
    assert (
        find_session_file(
            conv_id,
            str(project_dir),
            roots=(),
            antigravity_roots=(brain_root,),
        )
        == transcript
    )

    cwd, is_subagent = read_antigravity_conversation_cwd(conv_id, brain_root=brain_root)
    assert cwd == str(project_dir)
    assert is_subagent is False

    _sub_cwd, sub_flag = read_antigravity_conversation_cwd(
        "sub-conv", brain_root=brain_root
    )
    assert sub_flag is True


async def test_session_monitor_discovers_antigravity_transcript(tmp_path: Path) -> None:
    brain_root = tmp_path / "brain"
    project_dir = tmp_path / "demo-repo"
    project_dir.mkdir()
    conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    sub_conv_id = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    transcript = (
        brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n", encoding="utf-8")
    sub_transcript = (
        brain_root / sub_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    sub_transcript.parent.mkdir(parents=True)
    sub_transcript.write_text("{}\n", encoding="utf-8")

    _write_antigravity_summaries_db(
        tmp_path / "conversation_summaries.db",
        [
            (conv_id, f"file://{project_dir}", "", 0),
            (sub_conv_id, f"file://{project_dir}", conv_id, 1),
        ],
    )

    monitor = SessionMonitor(
        projects_path=tmp_path / "empty",
        state_file=tmp_path / "monitor_state.json",
    )
    window = SimpleNamespace(window_id="@1", cwd=str(project_dir))
    window_state = SimpleNamespace(agent_type=AGENT_ANTIGRAVITY)

    with (
        patch(
            "telegram_agent_bot.session_monitor._ANTIGRAVITY_BRAIN_ROOTS", (brain_root,)
        ),
        patch(
            "telegram_agent_bot.session_monitor.tmux_manager.list_windows",
            AsyncMock(return_value=[window]),
        ),
        patch(
            "telegram_agent_bot.session.session_manager.get_window_state",
            return_value=window_state,
        ),
    ):
        sessions = await monitor.scan_projects()

    assert len(sessions) == 1
    assert sessions[0].session_id == conv_id
    assert sessions[0].file_path == transcript
    assert sessions[0].cwd == str(project_dir.resolve())


def test_ux_repeat_last_profile_back_grid_and_approval_buttons() -> None:
    last = AgentProfile(
        agent_type=AGENT_ANTIGRAVITY,
        model="gemini-4-neon",
        reasoning_effort="high",
        permission_mode=PERMISSION_ASK,
    )
    _text, agent_markup = build_agent_picker(last_profile=last)
    first_row = agent_markup.inline_keyboard[0]
    assert len(first_row) == 1
    assert first_row[0].callback_data == CB_PROFILE_REPEAT
    assert "Repeat: Antigravity" in first_row[0].text

    _ptext, profile_markup = build_profile_picker(
        last,
        ("gemini-4-neon", "gemini-4-pro", "claude-sonnet-4"),
    )
    # 2-column model grid + CLI default button
    assert len(profile_markup.inline_keyboard[0]) == 2
    assert len(profile_markup.inline_keyboard[1]) == 2
    all_callbacks = [
        btn.callback_data for row in profile_markup.inline_keyboard for btn in row
    ]
    assert f"{CB_PROFILE_MODEL}default" in all_callbacks
    assert CB_PROFILE_BACK in all_callbacks

    # Semantic Approve / Reject shortcut row on approval prompts
    approval_kb = _build_interactive_keyboard("@7", ui_name="PermissionPrompt")
    assert approval_kb.inline_keyboard[0][0].text == "✅ Approve"
    assert approval_kb.inline_keyboard[0][0].callback_data == f"{CB_ASK_ENTER}@7"
    assert approval_kb.inline_keyboard[0][1].text == "❌ Reject"
    assert approval_kb.inline_keyboard[0][1].callback_data == f"{CB_ASK_ESC}@7"
    assert LAST_PROFILE_KEY == "last_agent_profile"


def _make_profile_callback_ctx(
    data: str,
    user_data: dict,
    deps: SimpleNamespace,
) -> CallbackContext:
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    context = MagicMock()
    context.user_data = user_data
    user = MagicMock()
    user.id = 12345
    return CallbackContext(
        update=MagicMock(),
        context=context,
        query=query,
        data=data,
        user=user,
        thread_id=42,
        deps=deps,
    )


async def test_profile_callbacks_repeat_back_default_model_and_confirm() -> None:
    show_settings = AsyncMock()
    show_picker = AsyncMock()
    continue_creation = AsyncMock()
    saved_profile = AgentProfile(
        agent_type=AGENT_ANTIGRAVITY,
        model="gemini-4-neon",
        reasoning_effort="high",
        fast_mode=False,
        permission_mode=PERMISSION_FULL,
    )
    deps = SimpleNamespace(
        config=SimpleNamespace(
            agent_type=AGENT_ANTIGRAVITY,
            antigravity_reasoning_effort="medium",
            claude_reasoning_effort="high",
            codex_reasoning_effort="medium",
        ),
        _resolve_profile_effort=MagicMock(return_value="medium"),
        _get_thread_id=MagicMock(return_value=42),
        _show_agent_profile_settings=show_settings,
        _show_agent_profile_picker=show_picker,
        _continue_creation_with_profile=continue_creation,
        _profile_from_context=MagicMock(return_value=saved_profile),
    )

    user_data: dict = {
        "_pending_thread_id": 42,
        PROFILE_AGENT_KEY: AGENT_ANTIGRAVITY,
        PROFILE_MODEL_KEY: "gemini-4-neon",
        PROFILE_EFFORT_KEY: "high",
    }
    ctx_default = _make_profile_callback_ctx(
        f"{CB_PROFILE_MODEL}default", user_data, deps
    )
    await handle_profile_model(ctx_default)
    assert user_data[PROFILE_MODEL_KEY] == ""
    assert user_data[PROFILE_EFFORT_KEY] == "medium"
    show_settings.assert_awaited_once()

    ctx_back = _make_profile_callback_ctx(CB_PROFILE_BACK, user_data, deps)
    await handle_profile_back(ctx_back)
    show_picker.assert_awaited_once_with(ctx_back.query, ctx_back.context, edit=True)

    ctx_confirm = _make_profile_callback_ctx(CB_PROFILE_CONFIRM, user_data, deps)
    await handle_profile_confirm(ctx_confirm)
    assert user_data[LAST_PROFILE_KEY] == saved_profile
    continue_creation.assert_awaited_once()

    # Repeat copies LAST_PROFILE_KEY back into the active profile keys
    repeat_data: dict = {
        "_pending_thread_id": 42,
        LAST_PROFILE_KEY: saved_profile,
    }
    ctx_repeat = _make_profile_callback_ctx(CB_PROFILE_REPEAT, repeat_data, deps)
    await handle_profile_repeat(ctx_repeat)
    assert repeat_data[PROFILE_AGENT_KEY] == AGENT_ANTIGRAVITY
    assert repeat_data[PROFILE_MODEL_KEY] == "gemini-4-neon"
    assert repeat_data[PROFILE_EFFORT_KEY] == "high"
    assert repeat_data[PROFILE_FAST_MODE_KEY] is False
    assert repeat_data[PROFILE_PERMISSION_MODE_KEY] == PERMISSION_FULL
    assert continue_creation.await_count == 2


def test_terminal_parser_yn_prompt_narrowed() -> None:
    real_prompt = "Allow run_command?\n  rm -rf ./build\nConfirm action [y/n]\n"
    assert is_interactive_ui(real_prompt) is True

    quoted_doc = (
        "Allow retries?\n"
        "Here is an example from the manual:\n"
        "Example output: overwrite config [y/n]\n"
    )
    assert is_interactive_ui(quoted_doc) is False
