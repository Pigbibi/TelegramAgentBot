"""Tests for Phase 1-3 architecture refactor: providers, lifecycle FSM, SQLite KV, and structured transports."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from telegram_agent_bot.agent_profile import (
    AGENT_ANTIGRAVITY,
    AGENT_CLAUDE,
    AGENT_CLAUDE_OFFICIAL,
    AGENT_CODEX,
    AGENT_CURSOR,
    PERMISSION_ASK,
    PERMISSION_FULL,
    AgentProfile,
)
from telegram_agent_bot.durable_state import DurableRuntimeStore
from telegram_agent_bot.monitor_state import MonitorState, TrackedSession
from telegram_agent_bot.providers import all_providers, get_provider
from telegram_agent_bot.topic_lifecycle import (
    InvalidTopicTransitionError,
    TopicLifecycleTracker,
    TopicPhase,
)
from telegram_agent_bot.transports import (
    AgentEvent,
    AgentEventKind,
    JsonRpcError,
    JsonRpcStdioClient,
    StreamJsonTransport,
    event_to_new_message,
    parse_stream_json_line,
)


def test_provider_registry_covers_all_supported_agents() -> None:
    registered = {p.agent_type for p in all_providers()}
    assert registered == {
        AGENT_CODEX,
        AGENT_CLAUDE,
        AGENT_CLAUDE_OFFICIAL,
        AGENT_CURSOR,
        AGENT_ANTIGRAVITY,
    }

    cfg = SimpleNamespace(
        codex_cli_command="codex",
        claude_command="claude",
        cursor_command="agent",
        antigravity_command="agy",
        codex_models=("gpt-5.4-mini",),
        claude_models=("claude-sonnet-4",),
        cursor_models=("gpt-5",),
        antigravity_models=("gemini-4-neon",),
        codex_reasoning_effort="medium",
        claude_reasoning_effort="high",
        antigravity_reasoning_effort="high",
        claude_default_permission_mode="ask",
        cursor_permission_mode="full",
        antigravity_permission_mode="ask",
    )

    agy = get_provider("agy")
    assert agy.agent_type == AGENT_ANTIGRAVITY
    assert agy.configured_command(cfg) == "agy"
    assert agy.configured_models(cfg) == ("gemini-4-neon",)
    assert agy.default_effort(cfg) == "high"
    assert agy.append_resume_args("agy", "conv-1") == "agy --conversation conv-1"
    assert (
        agy.apply_profile_flags(
            "agy --mode plan",
            AgentProfile(
                agent_type=AGENT_ANTIGRAVITY,
                model="gemini-4-neon",
                reasoning_effort="max",
                permission_mode=PERMISSION_FULL,
            ),
        )
        == "agy --model gemini-4-neon --effort max --dangerously-skip-permissions"
    )

    codex = get_provider(AGENT_CODEX)
    assert codex.login_args("codex") == ["codex", "login", "--device-auth"]
    assert codex.append_resume_args("codex", "abc") == "codex resume abc"
    assert (
        codex.apply_profile_flags(
            "codex --dangerously-bypass-approvals-and-sandbox",
            AgentProfile(
                agent_type=AGENT_CODEX,
                reasoning_effort="medium",
                permission_mode=PERMISSION_ASK,
            ),
        )
        == 'codex -c model_reasoning_effort="medium" --sandbox workspace-write --ask-for-approval on-request'
    )

    claude = get_provider(AGENT_CLAUDE)
    assert claude.login_args("claude") == ["claude", "auth", "login"]
    assert claude.append_resume_args("claude", "s1") == "claude --resume s1"
    assert get_provider(AGENT_CLAUDE_OFFICIAL).configured_models(cfg) == ()
    assert get_provider(AGENT_CURSOR).default_permission(cfg) == "full"


def test_topic_lifecycle_fsm_and_sqlite_persistence(tmp_path: Path) -> None:
    store = DurableRuntimeStore(tmp_path / "durable_state.sqlite3")
    store.initialize()
    tracker = TopicLifecycleTracker(store=store)

    assert tracker.get(1, 100).phase == TopicPhase.IDLE
    rec = tracker.transition(1, 100, TopicPhase.STARTING, window_id="@1", strict=True)
    assert rec.phase == TopicPhase.STARTING
    tracker.transition(1, 100, TopicPhase.RUNNING, strict=True)
    tracker.transition(
        1, 100, TopicPhase.WAITING_APPROVAL, reason="tool_confirm", strict=True
    )
    with pytest.raises(InvalidTopicTransitionError):
        tracker.transition(1, 100, TopicPhase.HIBERNATED, strict=True)

    # Reload from SQLite to verify durability across restarts
    reloaded = TopicLifecycleTracker(store=store)
    persisted = reloaded.get(1, 100)
    assert persisted.phase == TopicPhase.WAITING_APPROVAL
    assert persisted.window_id == "@1"
    assert persisted.reason == "tool_confirm"

    reloaded.clear(1, 100)
    assert reloaded.get(1, 100).phase == TopicPhase.IDLE
    assert store.get_topic_lifecycle(1, 100) is None


def test_monitor_state_migrates_legacy_json_to_sqlite(tmp_path: Path) -> None:
    store = DurableRuntimeStore(tmp_path / "durable_state.sqlite3")
    store.initialize()
    legacy_json = tmp_path / "monitor_state.json"
    legacy_json.write_text(
        json.dumps(
            {
                "tracked_sessions": {
                    "conv-1": {
                        "session_id": "conv-1",
                        "file_path": "/tmp/conv-1.jsonl",
                        "last_byte_offset": 256,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    state = MonitorState(state_file=legacy_json, durable_store=store)
    state.load()
    tracked = state.get_session("conv-1")
    assert tracked is not None
    assert tracked.last_byte_offset == 256

    # Removing the legacy JSON file still loads cleanly from SQLite
    legacy_json.unlink()
    state.update_session(
        TrackedSession(
            session_id="conv-1", file_path="/tmp/conv-1.jsonl", last_byte_offset=512
        )
    )
    state.save()

    reloaded = MonitorState(state_file=tmp_path / "missing.json", durable_store=store)
    reloaded.load()
    reloaded_session = reloaded.get_session("conv-1")
    assert reloaded_session is not None
    assert reloaded_session.last_byte_offset == 512


def test_stream_json_parser_and_new_message_bridge() -> None:
    events = parse_stream_json_line(
        json.dumps(
            {
                "conversation_id": "conv-9",
                "status": "SUCCESS",
                "response": "Done!",
            }
        )
    )
    assert [e.kind for e in events] == [
        AgentEventKind.TEXT,
        AgentEventKind.TURN_COMPLETE,
    ]
    msg = event_to_new_message(events[0])
    assert msg is not None
    assert msg.session_id == "conv-9"
    assert msg.text == "Done!"
    assert msg.content_type == "text"

    err_events = parse_stream_json_line(
        json.dumps({"type": "error", "error": "quota exceeded", "code": "rate_limit"}),
        fallback_session_id="conv-9",
    )
    assert len(err_events) == 1
    err_msg = event_to_new_message(err_events[0])
    assert err_msg is not None
    assert err_msg.error_code == "rate_limit"


async def test_stream_json_transport_executes_subprocess(tmp_path: Path) -> None:
    fake_cli = tmp_path / "fake_agy.py"
    fake_cli.write_text(
        "import json, sys\n"
        "print(json.dumps({'conversation_id': 'c-42', 'type': 'assistant', "
        "'message': {'content': [{'type': 'thinking', 'thinking': 'plan'}, "
        "{'type': 'text', 'text': 'Hello structured world'}]}}))\n"
        "print(json.dumps({'conversation_id': 'c-42', 'status': 'SUCCESS', "
        "'response': 'Hello structured world'}))\n",
        encoding="utf-8",
    )
    transport = StreamJsonTransport(
        AgentProfile(agent_type=AGENT_ANTIGRAVITY, model="gemini-4-neon"),
        command=f"{sys.executable} {fake_cli}",
    )
    argv = transport.build_argv("hi", session_id="c-1")
    assert "--output-format" in argv
    assert "stream-json" in argv
    assert "--conversation" in argv

    collected: list[AgentEvent] = []
    async for event in transport.run_turn("hi", cwd=str(tmp_path)):
        collected.append(event)

    assert [e.kind for e in collected] == [
        AgentEventKind.THINKING,
        AgentEventKind.TEXT,
        AgentEventKind.TURN_COMPLETE,
    ]
    assert collected[1].text == "Hello structured world"
    assert collected[1].session_id == "c-42"


async def test_json_rpc_stdio_client_request_error_and_notification(
    tmp_path: Path,
) -> None:
    fake_server = tmp_path / "fake_rpc.py"
    fake_server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'ping':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'status', 'params': {'ok': True}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'pong': True}}), flush=True)\n"
        "    elif req.get('method') == 'fail':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'error': {'code': -32000, 'message': 'boom'}}), flush=True)\n",
        encoding="utf-8",
    )

    client = JsonRpcStdioClient([sys.executable, str(fake_server)], cwd=str(tmp_path))
    await client.start()
    try:
        result = await client.request("ping")
        assert result == {"pong": True}
        notification = await client.notifications.get()
        assert notification["method"] == "status"

        with pytest.raises(JsonRpcError, match="boom"):
            await client.request("fail")
    finally:
        await client.close()


async def test_stream_json_permission_stripping_env_scrubbing_and_early_close(
    tmp_path: Path,
) -> None:
    # 1. Strip dangerous base command permission flag & apply ASK safety flags
    claude_ask = StreamJsonTransport(
        AgentProfile(agent_type=AGENT_CLAUDE, permission_mode=PERMISSION_ASK),
        command="claude --dangerously-skip-permissions",
    )
    argv = claude_ask.build_argv("hello")
    assert "--dangerously-skip-permissions" not in argv
    assert "--permission-mode" in argv
    assert "default" in argv

    # 2. Subprocess env must scrub SENSITIVE_ENV_VARS and early close must terminate child
    fake_slow = tmp_path / "fake_slow.py"
    fake_slow.write_text(
        "import json, os, time\n"
        "token_present = 'TELEGRAM_BOT_TOKEN' in os.environ\n"
        "print(json.dumps({'conversation_id': 'c-env', 'response': f'leaked={token_present}'}), flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    transport = StreamJsonTransport(
        AgentProfile(agent_type=AGENT_ANTIGRAVITY, permission_mode=PERMISSION_ASK),
        command=f"{sys.executable} {fake_slow}",
    )
    stream = transport.run_turn("ping", cwd=str(tmp_path))
    first = await anext(stream)
    assert first.text == "leaked=False"
    await stream.aclose()
    assert transport._process is None


def test_monitor_state_stays_dirty_when_sqlite_save_fails(tmp_path: Path) -> None:
    class FailingStore:
        def load_state_document(self, *_args, **_kwargs):
            raise RuntimeError("db locked")

        def save_state_document(self, *_args, **_kwargs):
            raise RuntimeError("db locked")

    json_file = tmp_path / "monitor_state.json"
    state = MonitorState(state_file=json_file, durable_store=FailingStore())
    state.load()
    state.update_session(
        TrackedSession(session_id="s1", file_path="/tmp/s1.jsonl", last_byte_offset=42)
    )
    state.save()
    assert state._dirty is True
    assert get_provider(AGENT_ANTIGRAVITY).login_args("agy") == [
        "agy",
        "login",
        "--device-auth",
    ]
