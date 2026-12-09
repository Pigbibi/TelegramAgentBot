"""Terminal output parser — detects supported agent UI elements in pane text.

Parses captured tmux pane content to detect:
  - Interactive UIs (AskUserQuestion, ExitPlanMode, Permission Prompt,
    RestoreCheckpoint) via regex-based UIPattern matching with top/bottom
    delimiters.
  - Status line (spinner characters + working text) by scanning from bottom up.

Agent-specific text patterns live here. To support a new UI type or a changed
CLI version, edit UI_PATTERNS / STATUS_SPINNERS.

Key functions: is_interactive_ui(), extract_interactive_content(),
is_codex_input_ready(), parse_status_line(), parse_status_update(),
strip_pane_chrome(), extract_bash_output().
"""

import hashlib
import re
from dataclasses import dataclass


@dataclass
class InteractiveUIContent:
    """Content extracted from an interactive UI."""

    content: str  # The extracted display content
    name: str = ""  # Pattern name that matched (e.g. "AskUserQuestion")


@dataclass(frozen=True)
class UIPattern:
    """A text-marker pair that delimits an interactive UI region.

    Extraction scans lines top-down: the first line matching any `top` pattern
    marks the start, the first subsequent line matching any `bottom` pattern
    marks the end.  Both boundary lines are included in the extracted content.

    ``top`` and ``bottom`` are tuples of compiled regexes — any single match
    is sufficient.  This accommodates wording changes across Codex
    versions (e.g. a reworded confirmation prompt).
    """

    name: str  # Descriptive label (not used programmatically)
    top: tuple[re.Pattern[str], ...]
    bottom: tuple[re.Pattern[str], ...]
    min_gap: int = 2  # minimum lines between top and bottom (inclusive)


# ── UI pattern definitions (order matters — first match wins) ────────────

UI_PATTERNS: list[UIPattern] = [
    UIPattern(
        name="ExitPlanMode",
        top=(
            re.compile(r"^\s*Would you like to proceed\?"),
            # v2.1.29+: longer prefix that may wrap across lines
            re.compile(r"^\s*Codex has written up a plan"),
        ),
        bottom=(
            re.compile(r"^\s*ctrl-g to edit in "),
            re.compile(r"^\s*Esc to (cancel|exit)"),
        ),
    ),
    UIPattern(
        name="AskUserQuestion",
        top=(re.compile(r"^\s*←\s+[☐✔☒]"),),  # Multi-tab: no bottom needed
        bottom=(),
        min_gap=1,
    ),
    UIPattern(
        name="AskUserQuestion",
        top=(re.compile(r"^\s*[☐✔☒]"),),  # Single-tab: bottom required
        bottom=(re.compile(r"^\s*Enter to select"),),
        min_gap=1,
    ),
    UIPattern(
        name="PermissionPrompt",
        top=(
            re.compile(r"^\s*Field\s+\d+/\d+\s*$"),
            re.compile(r"^\s*Allow .+\?$"),
            re.compile(r"^\s*Do you want to proceed\?"),
            re.compile(r"^\s*Do you want to make this edit"),
            re.compile(r"^\s*Do you want to create \S"),
            re.compile(r"^\s*Do you want to delete \S"),
        ),
        bottom=(
            re.compile(r"^\s*Esc to cancel", re.IGNORECASE),
            re.compile(r"^\s*enter to submit\s*\|\s*esc to cancel", re.IGNORECASE),
            re.compile(
                r"^\s*(?:(?:press\s+y|allow|approve|confirm|proceed|continue|accept|reject)\b.*)?\[y/n\]\s*$",
                re.IGNORECASE,
            ),
        ),
    ),
    UIPattern(
        # Startup directory trust prompt shown before a fresh Codex TUI is ready.
        name="DirectoryTrust",
        top=(
            re.compile(
                r"^\s*Do you trust the contents of this directory\?",
                re.IGNORECASE,
            ),
        ),
        bottom=(re.compile(r"^\s*Press enter to continue", re.IGNORECASE),),
        min_gap=2,
    ),
    UIPattern(
        # Cursor Agent requires an explicit trust decision for a new workspace.
        name="CursorWorkspaceTrust",
        top=(re.compile(r"^\s*│\s*⚠ Workspace Trust Required\s*│?\s*$"),),
        bottom=(
            re.compile(
                r"^\s*│\s*Use arrow keys to navigate, Enter to select, "
                r"or press the key shown\s*│?\s*$",
                re.IGNORECASE,
            ),
        ),
        min_gap=2,
    ),
    UIPattern(
        # Cursor Agent command approval prompts must be surfaced to the user.
        name="CursorCommandApproval",
        top=(re.compile(r"^\s*Run .+ command\?\s*$", re.IGNORECASE),),
        bottom=(
            re.compile(r"^\s*&.*\bEsc\b.*$", re.IGNORECASE),
            re.compile(
                r"^\s*Skip & tell the agent what to do instead\s*\(esc or n\)\s*$",
                re.IGNORECASE,
            ),
        ),
        min_gap=2,
    ),
    UIPattern(
        # Codex command approval prompt shown by newer CLIs.
        name="CommandApproval",
        top=(
            re.compile(r"^\s*Would you like to run the following command\?"),
            re.compile(r"^\s*Would you like to make the following edits?\?"),
        ),
        bottom=(
            re.compile(
                r"^\s*Press enter to confirm or esc to cancel",
                re.IGNORECASE,
            ),
        ),
    ),
    UIPattern(
        # Permission menu with numbered choices (no "Esc to cancel" line)
        name="PermissionPrompt",
        top=(re.compile(r"^\s*❯\s*1\.\s*Yes"),),
        bottom=(),
        min_gap=2,
    ),
    UIPattern(
        # Bash command approval
        name="BashApproval",
        top=(
            re.compile(r"^\s*Bash command\s*$"),
            re.compile(r"^\s*This command requires approval"),
        ),
        bottom=(re.compile(r"^\s*Esc to cancel"),),
    ),
    UIPattern(
        name="RestoreCheckpoint",
        top=(re.compile(r"^\s*Restore the code"),),
        bottom=(re.compile(r"^\s*Enter to continue"),),
    ),
    UIPattern(
        # Codex and Claude Code use different layouts for their native plugin
        # browsers, but both expose the same keyboard controls over tmux.
        name="Plugins",
        top=(
            re.compile(r"^\s*Plugins\s*$"),
            re.compile(r"^\s*Plugins\s+Discover\s+Installed"),
        ),
        bottom=(
            re.compile(r"space enable/disable.*esc close", re.IGNORECASE),
            re.compile(r"Type to search.*Esc to go back", re.IGNORECASE),
        ),
        min_gap=1,
    ),
    UIPattern(
        name="Skills",
        top=(re.compile(r"^\s*Skills\s*$"),),
        bottom=(
            re.compile(r"Press enter to confirm or esc to go back", re.IGNORECASE),
            re.compile(r"Esc to close", re.IGNORECASE),
        ),
        min_gap=1,
    ),
    UIPattern(
        name="Settings",
        top=(
            re.compile(r"^\s*Settings:.*tab to cycle"),
            re.compile(r"^\s*Select model"),
        ),
        bottom=(
            re.compile(r"Esc to cancel"),
            re.compile(r"Esc to exit"),
            re.compile(r"Enter to confirm"),
            re.compile(r"^\s*Type to filter"),
        ),
    ),
    UIPattern(
        # Codex hook trust review screen. This can block unattended Telegram
        # sessions before SessionStart writes the window/session map.
        name="HookTrust",
        top=(
            re.compile(r"^\s*Hooks\s*$"),
            re.compile(r"^\s*Lifecycle hooks from config"),
        ),
        bottom=(
            re.compile(r"Press t to trust all", re.IGNORECASE),
            re.compile(r"enter to review hooks", re.IGNORECASE),
        ),
    ),
]


# ── Post-processing ──────────────────────────────────────────────────────

_RE_LONG_DASH = re.compile(r"^─{5,}$")


def _shorten_separators(text: str) -> str:
    """Replace lines of 5+ ─ characters with exactly ─────."""
    return "\n".join(
        "─────" if _RE_LONG_DASH.match(line) else line for line in text.split("\n")
    )


# ── Core extraction ──────────────────────────────────────────────────────


def _try_extract(lines: list[str], pattern: UIPattern) -> InteractiveUIContent | None:
    """Try to extract content matching a single UI pattern.

    When ``pattern.bottom`` is empty, the region extends from the top marker
    to the last non-empty line (used for multi-tab AskUserQuestion where the
    bottom delimiter varies by tab).
    """
    top_idx: int | None = None
    bottom_idx: int | None = None

    for i, line in enumerate(lines):
        if top_idx is None:
            if any(p.search(line) for p in pattern.top):
                top_idx = i
        elif pattern.bottom and any(p.search(line) for p in pattern.bottom):
            bottom_idx = i
            break

    if top_idx is None:
        return None

    # No bottom patterns → use last non-empty line as boundary
    if not pattern.bottom:
        for i in range(len(lines) - 1, top_idx, -1):
            if lines[i].strip():
                bottom_idx = i
                break

    if bottom_idx is None or bottom_idx - top_idx < pattern.min_gap:
        return None

    content = "\n".join(lines[top_idx : bottom_idx + 1]).rstrip()
    return InteractiveUIContent(content=_shorten_separators(content), name=pattern.name)


# ── Public API ───────────────────────────────────────────────────────────


def extract_interactive_content(pane_text: str) -> InteractiveUIContent | None:
    """Extract content from an interactive UI in terminal output.

    Tries each UI pattern in declaration order; first match wins.
    Returns None if no recognizable interactive UI is found.
    """
    if not pane_text:
        return None

    lines = pane_text.strip().split("\n")
    for pattern in UI_PATTERNS:
        result = _try_extract(lines, pattern)
        if result:
            return result
    return None


def is_interactive_ui(pane_text: str) -> bool:
    """Check if terminal currently shows an interactive UI."""
    return extract_interactive_content(pane_text) is not None


# ── Status line parsing ─────────────────────────────────────────────────

# Spinner characters Codex uses in its status line
STATUS_SPINNERS = frozenset(["·", "✻", "✽", "✶", "✳", "✢"])
_PROGRESS_BULLETS = ("•", "◦")
_PROMPT_PREFIXES = ("›", "❯")
_CURSOR_IDLE_PROMPT = "→ Plan, search, build anything"
_CURSOR_FOLLOWUP_PROMPT_RE = re.compile(r"^→ .+\bfollow-up$", re.IGNORECASE)
_CURSOR_BUSY_PROMPT_RE = re.compile(
    r"^→ .*\b(?:esc|escape) to interrupt\b.*$",
    re.IGNORECASE,
)
_MAX_PROGRESS_LINES = 8
_MAX_PROGRESS_CHARS = 1000
_COMPLETION_STATUS_RE = re.compile(
    r"^(?:brewed|cooked|worked)\s+for\s+\d+(?:\.\d+)?s$",
    re.IGNORECASE,
)
_AUTH_ERROR_MARKERS = (
    "access token could not be refreshed",
    "refresh token was revoked",
    "please log out and sign in again",
    "please sign in again",
    "logged out or signed in to another account",
    "sign in with chatgpt",
    "sign in with device code",
    "provide your own api key",
    "login timed out",
)
_AGENT_CLI_ERROR_RE = re.compile(
    r"^\s*(?:error:|fatal error:|unknown option|invalid option)",
    re.IGNORECASE,
)
_AGENT_CLI_USAGE_RE = re.compile(r"^\s*usage:\s+\S", re.IGNORECASE)
_AGENT_COMMAND_NOT_FOUND_RE = re.compile(
    r"(?:command not found|no such file or directory)", re.IGNORECASE
)
_SHELL_PROMPT_RE = re.compile(r"(?:\$|#|%|>)\s*$")


def parse_status_line(pane_text: str) -> str | None:
    """Extract the Codex status line from terminal output.

    The status line (spinner + working text) appears immediately above
    the chrome separator (a full line of ``─`` characters).  We locate
    the separator first, then check the line just above it — this avoids
    false positives from ``·`` bullets in Codex's regular output.

    Returns the text after the spinner, or None if no status line found.
    """
    if not pane_text:
        return None

    lines = pane_text.split("\n")

    # Find the chrome separator: topmost ──── line in the last 10 lines
    chrome_idx: int | None = None
    search_start = max(0, len(lines) - 10)
    for i in range(search_start, len(lines)):
        stripped = lines[i].strip()
        if len(stripped) >= 20 and all(c == "─" for c in stripped):
            chrome_idx = i
            break

    if chrome_idx is None:
        return None  # No chrome visible — can't determine status

    # Check lines just above the separator (skip blanks, up to 4 lines)
    for i in range(chrome_idx - 1, max(chrome_idx - 5, -1), -1):
        line = lines[i].strip()
        if not line:
            continue
        if line[0] in STATUS_SPINNERS:
            return line[1:].strip()
        # First non-empty line above separator isn't a spinner → no status
        return None
    return None


def is_codex_input_ready(pane_text: str) -> bool:
    """Return True when a supported agent TUI is ready for a new prompt."""
    if codex_input_text(pane_text) is not None:
        return True

    if not pane_text or parse_status_update(pane_text) or is_interactive_ui(pane_text):
        return False

    tail = [line.strip() for line in pane_text.splitlines()[-12:]]
    if any(_CURSOR_BUSY_PROMPT_RE.fullmatch(line) for line in tail):
        return False
    return _CURSOR_IDLE_PROMPT in tail or any(
        _CURSOR_FOLLOWUP_PROMPT_RE.fullmatch(line) for line in tail
    )


def _is_prompt_line(stripped: str) -> bool:
    return stripped in _PROMPT_PREFIXES or stripped.startswith(("› ", "❯ "))


def _current_turn_lines(lines: list[str]) -> list[str]:
    """Return the pane slice most likely to describe the current prompt result."""
    stripped_lines = [line.strip() for line in lines]
    prompt_indexes = [
        index
        for index, stripped in enumerate(stripped_lines)
        if _is_prompt_line(stripped)
    ]
    if not prompt_indexes:
        return lines[-20:]

    last_prompt = prompt_indexes[-1]
    last_prompt_text = stripped_lines[last_prompt]
    if last_prompt_text in _PROMPT_PREFIXES and len(prompt_indexes) >= 2:
        previous_prompt = prompt_indexes[-2]
        return lines[previous_prompt + 1 : last_prompt]

    return lines[last_prompt + 1 :]


def codex_interruption_fingerprint(pane_text: str) -> str | None:
    """Identify a visible interruption in the current Codex turn.

    Codex can return to its prompt with ``Conversation interrupted`` without
    appending a ``task_complete`` event to the transcript.  Limit detection to
    the current turn so an older interruption left in tmux scrollback does not
    generate a false alert during a later turn.
    """
    if not pane_text:
        return None

    visible_lines = strip_pane_chrome(pane_text.splitlines())
    current_turn = "\n".join(_current_turn_lines(visible_lines)).strip()
    normalized = " ".join(current_turn.lower().split())
    if "conversation interrupted" not in normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_auth_error_message(pane_text: str) -> str | None:
    """Return the current Codex auth error shown in the pane, if any.

    Old auth errors can remain visible in tmux scrollback after a later prompt has
    started.  Limit detection to the current prompt result so those stale lines do
    not cause the bot to recreate an active window.
    """
    if not pane_text:
        return None

    visible_lines = strip_pane_chrome(pane_text.split("\n"))
    segment = "\n".join(_current_turn_lines(visible_lines)).strip()
    if not segment:
        return None

    normalized = " ".join(segment.lower().split())
    if not any(marker in normalized for marker in _AUTH_ERROR_MARKERS):
        return None
    return segment


def is_agent_cli_startup_error(pane_text: str) -> bool:
    """Recognize a CLI launch error screen instead of treating it as busy work."""
    if not pane_text:
        return False
    lines = [line.strip() for line in pane_text.splitlines()[-30:]]
    if not any(_SHELL_PROMPT_RE.search(line) for line in lines[-5:]):
        return False
    return any(_AGENT_COMMAND_NOT_FOUND_RE.search(line) for line in lines) or (
        any(_AGENT_CLI_ERROR_RE.search(line) for line in lines)
        and any(_AGENT_CLI_USAGE_RE.search(line) for line in lines)
    )


def codex_input_text(pane_text: str) -> str | None:
    """Return the visible Codex input-row text, or None when not input-ready.

    Empty string means the prompt is focused and ready. A non-empty value means
    Codex already has unsubmitted text in the input row.
    """
    if not pane_text:
        return None

    if parse_status_update(pane_text):
        return None

    if is_interactive_ui(pane_text):
        return None

    lines = pane_text.split("\n")
    tail = lines[-12:]
    prompt_idx: int | None = None
    prompt_text = ""

    for idx in range(len(tail) - 1, -1, -1):
        stripped = tail[idx].strip()
        if not stripped:
            continue
        if stripped in _PROMPT_PREFIXES:
            prompt_idx = idx
            prompt_text = ""
            break
        if stripped.startswith("› ") or stripped.startswith("❯ "):
            prompt_idx = idx
            prompt_text = stripped[1:].strip()
            break

    if prompt_idx is None:
        return None

    parts = [prompt_text] if prompt_text else []
    for line in tail[prompt_idx + 1 :]:
        stripped = line.strip()
        if not stripped:
            break
        if "gpt-" in stripped or "· ~" in stripped:
            break
        if stripped.startswith(_PROMPT_PREFIXES):
            break
        if line[:1].isspace():
            parts.append(stripped)
            continue
        break

    return " ".join(parts).strip()


def _truncate_progress_text(text: str) -> str:
    """Keep public progress updates compact for Telegram status edits."""
    lines = text.splitlines()
    if len(lines) > _MAX_PROGRESS_LINES:
        lines = lines[:_MAX_PROGRESS_LINES]
        lines.append("…")
    text = "\n".join(line.rstrip() for line in lines).strip()
    if len(text) > _MAX_PROGRESS_CHARS:
        text = text[: _MAX_PROGRESS_CHARS - 1].rstrip() + "…"
    return text


def parse_public_progress_block(pane_text: str) -> str | None:
    """Extract the latest public progress block shown in the terminal.

    This only uses text that is already visible in the tmux pane, such as:
      - ``• Explored``
      - ``• Ran ...``
      - ``• Searched ...``
      - ``◦ Searching the web``

    It does not expose hidden reasoning. Returns the most recent visible block,
    or ``None`` if nothing suitable is found.
    """
    if not pane_text:
        return None

    lines = strip_pane_chrome(pane_text.split("\n"))
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return None

    # Only inspect the recent tail where Codex renders progress updates.
    lines = lines[max(0, len(lines) - 40) :]

    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if not _is_progress_start(stripped):
            continue

        block_lines = [lines[idx].rstrip()]
        for next_idx in range(idx + 1, len(lines)):
            next_stripped = lines[next_idx].rstrip()
            next_trimmed = next_stripped.strip()
            if not next_trimmed:
                break
            if next_trimmed.startswith(_PROMPT_PREFIXES):
                break
            if next_trimmed.startswith(_PROGRESS_BULLETS):
                break
            if not _is_progress_continuation(next_stripped):
                break
            block_lines.append(next_stripped)

        return _truncate_progress_text("\n".join(block_lines))

    return None


def _is_progress_start(stripped: str) -> bool:
    return stripped.startswith(_PROGRESS_BULLETS)


def _is_progress_continuation(stripped: str) -> bool:
    if not stripped:
        return False
    if stripped.startswith(_PROGRESS_BULLETS):
        return False
    if stripped.startswith(_PROMPT_PREFIXES):
        return False
    first = stripped[0]
    return first.isspace() or first in {"│", "└", "…"}


def _parse_tail_progress_block(pane_text: str) -> str | None:
    """Extract a progress block only when it is the current visible tail."""
    if not pane_text:
        return None

    lines = pane_text.split("\n")
    if not lines:
        return None

    lines = lines[max(0, len(lines) - 40) :]
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if not _is_progress_start(stripped):
            continue

        block_lines = [lines[idx].rstrip()]
        block_end = idx
        for next_idx in range(idx + 1, len(lines)):
            next_stripped = lines[next_idx].rstrip()
            next_trimmed = next_stripped.strip()
            if not next_trimmed:
                break
            if _is_chrome_separator(next_trimmed):
                break
            if next_trimmed.startswith(_PROMPT_PREFIXES):
                break
            if next_trimmed.startswith(_PROGRESS_BULLETS):
                break
            if not _is_progress_continuation(next_stripped):
                break
            block_lines.append(next_stripped)
            block_end = next_idx

        for next_idx in range(block_end + 1, len(lines)):
            next_trimmed = lines[next_idx].strip()
            if not next_trimmed:
                continue
            if _is_chrome_separator(next_trimmed):
                return _truncate_progress_text("\n".join(block_lines))
            if next_trimmed.startswith(_PROMPT_PREFIXES):
                block = _truncate_progress_text("\n".join(block_lines))
                return block if _is_active_progress_block(block) else None
            return None

        return _truncate_progress_text("\n".join(block_lines))

    return None


def _is_chrome_separator(stripped: str) -> bool:
    return len(stripped) >= 20 and all(c == "─" for c in stripped)


def _is_active_progress_block(progress_block: str | None) -> bool:
    if not progress_block:
        return False

    normalized = progress_block.lower()
    return (
        normalized.startswith("• working")
        or normalized.startswith("◦ working")
        or "esc to interrupt" in normalized
    )


def parse_status_update(pane_text: str) -> str | None:
    """Build the best Telegram status text from a tmux pane capture.

    Prefer a recent public progress block when Codex is actively working, and
    keep the old spinner/status-line behavior as a fallback.
    """
    status_line = parse_status_line(pane_text)
    progress_block = parse_public_progress_block(pane_text)
    tail_progress_block = _parse_tail_progress_block(pane_text)

    if not status_line and _is_active_progress_block(tail_progress_block):
        return tail_progress_block

    if not status_line:
        return None

    # Claude Code leaves a final "Brewed/Worked for ..." line in its TUI.
    # Codex has an equivalent completion footer. It is not active progress and
    # must not become a persistent Telegram status message.
    if _COMPLETION_STATUS_RE.fullmatch(status_line.strip()):
        return None

    if progress_block:
        if status_line not in progress_block:
            return f"{progress_block}\n\n⏳ {status_line}"
        return progress_block

    return status_line


# ── Pane chrome stripping & bash output extraction ─────────────────────


def strip_pane_chrome(lines: list[str]) -> list[str]:
    """Strip Codex's bottom chrome (prompt area + status bar).

    The bottom of the pane looks like::

        ────────────────────────  (separator)
        ❯                        (prompt)
        ────────────────────────  (separator)
          [Opus 4.6] Context: 34%
          ⏵⏵ bypass permissions…

    This function finds the topmost ``────`` separator in the last 10 lines
    and strips everything from there down.
    """
    search_start = max(0, len(lines) - 10)
    for i in range(search_start, len(lines)):
        stripped = lines[i].strip()
        if len(stripped) >= 20 and all(c == "─" for c in stripped):
            return lines[:i]
    return lines


def extract_bash_output(pane_text: str, command: str) -> str | None:
    """Extract ``!`` command output from a captured tmux pane.

    Searches from the bottom for the ``! <command>`` echo line, then
    returns that line and everything below it (including the ``⎿`` output).
    Returns *None* if the command echo wasn't found.
    """
    lines = strip_pane_chrome(pane_text.splitlines())

    # Find the last "! <command>" echo line (search from bottom).
    # Match on the first 10 chars of the command in case the line is truncated.
    cmd_idx: int | None = None
    match_prefix = command[:10]
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped.startswith(f"! {match_prefix}") or stripped.startswith(
            f"!{match_prefix}"
        ):
            cmd_idx = i
            break

    if cmd_idx is None:
        return None

    # Include the command echo line and everything after it
    raw_output = lines[cmd_idx:]

    # Strip trailing empty lines
    while raw_output and not raw_output[-1].strip():
        raw_output.pop()

    if not raw_output:
        return None

    return "\n".join(raw_output).strip()


# ── Usage modal parsing ──────────────────────────────────────────────────────────


@dataclass
class UsageInfo:
    """Parsed output from Codex's /usage modal."""

    raw_text: str  # Full captured pane text
    parsed_lines: list[str]  # Cleaned content lines from the modal


def parse_usage_output(pane_text: str) -> UsageInfo | None:
    """Extract usage information from Codex's /usage settings tab.

    The /usage modal shows a Settings overlay with a "Usage" tab containing
    progress bars and reset times.  This parser looks for the Settings header
    line, then collects all content until "Esc to cancel".

    Returns UsageInfo with cleaned lines, or None if not detected.
    """
    if not pane_text:
        return None

    lines = pane_text.strip().split("\n")

    # Find the Settings header that indicates we're in the usage modal
    start_idx: int | None = None
    end_idx: int | None = None

    for i, line in enumerate(lines):
        stripped = line.strip()
        if start_idx is None:
            # The usage tab header line
            if "Settings:" in stripped and "Usage" in stripped:
                start_idx = i + 1  # skip the header itself
        else:
            if stripped.startswith("Esc to"):
                end_idx = i
                break

    if start_idx is None:
        return None
    if end_idx is None:
        end_idx = len(lines)

    # Collect content lines, stripping progress bar characters and whitespace
    cleaned: list[str] = []
    for line in lines[start_idx:end_idx]:
        # Strip the line but preserve meaningful content
        stripped = line.strip()
        if not stripped:
            continue
        # Remove progress bar block characters but keep the rest
        # Progress bars are like: █████▋   38% used
        # Strip leading block chars, keep the percentage
        stripped = re.sub(r"^[\u2580-\u259f\s]+", "", stripped).strip()
        if stripped:
            cleaned.append(stripped)

    if cleaned:
        return UsageInfo(raw_text=pane_text, parsed_lines=cleaned)

    return None
