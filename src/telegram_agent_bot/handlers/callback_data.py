"""Callback data constants for Telegram inline keyboards.

Defines all CB_* prefixes used for routing callback queries in the bot.
Each prefix identifies a specific action or navigation target.

Constants:
  - CB_HISTORY_*: History pagination
  - CB_ROOT_*: Project root picker
  - CB_DIR_*: Directory browser navigation
  - CB_WIN_*: Window picker (bind existing unbound window)
  - CB_SCREENSHOT_*: Screenshot refresh
  - CB_ASK_*: Interactive UI navigation (arrows, enter, esc)
  - CB_KEYS_PREFIX: Screenshot control keys (kb:<key_id>:<window>)
"""

# History pagination
CB_HISTORY_PREV = "hp:"  # history page older
CB_HISTORY_NEXT = "hn:"  # history page newer

# Directory browser
CB_ROOT_SELECT = "rt:sel:"
CB_ROOT_CANCEL = "rt:cancel"
CB_DIR_SELECT = "db:sel:"
CB_DIR_UP = "db:up"
CB_DIR_CONFIRM = "db:confirm"
CB_DIR_CANCEL = "db:cancel"
CB_DIR_PAGE = "db:page:"

# Window picker (bind existing unbound window)
CB_WIN_BIND = "wb:sel:"  # wb:sel:<index>
CB_WIN_NEW = "wb:new"  # proceed to directory browser
CB_WIN_CANCEL = "wb:cancel"

# Screenshot
CB_SCREENSHOT_REFRESH = "ss:ref:"

# Codex CLI update prompt
CB_CODEX_UPDATE_APPLY = "cu:apply"
CB_CODEX_UPDATE_DISMISS = "cu:dismiss"

# Interactive UI (aq: prefix kept for backward compatibility)
CB_ASK_UP = "aq:up:"  # aq:up:<window>
CB_ASK_DOWN = "aq:down:"  # aq:down:<window>
CB_ASK_LEFT = "aq:left:"  # aq:left:<window>
CB_ASK_RIGHT = "aq:right:"  # aq:right:<window>
CB_ASK_ESC = "aq:esc:"  # aq:esc:<window>
CB_ASK_ENTER = "aq:enter:"  # aq:enter:<window>
CB_ASK_SPACE = "aq:spc:"  # aq:spc:<window>
CB_ASK_TAB = "aq:tab:"  # aq:tab:<window>
CB_ASK_REFRESH = "aq:ref:"  # aq:ref:<window>
CB_ASK_TRUST = "aq:trust:"  # aq:trust:<window>

# Session picker (resume existing session)
CB_SESSION_SELECT = "rs:sel:"  # rs:sel:<index>
CB_SESSION_NEW = "rs:new"  # start a new session
CB_SESSION_CANCEL = "rs:cancel"  # cancel

# Per-topic agent profile selection
CB_PROFILE_AGENT = "ap:agent:"  # ap:agent:codex|claude|cursor|antigravity
CB_PROFILE_MODEL = "ap:model:"  # ap:model:<index>|default
CB_PROFILE_EFFORT = "ap:effort:"  # ap:effort:<level>
CB_PROFILE_FAST = "ap:fast:"  # ap:fast:on|off
CB_PROFILE_PERMISSION = "ap:permission:"  # ap:permission:ask|full
CB_PROFILE_BACK = "ap:back"
CB_PROFILE_REPEAT = "ap:repeat"
CB_PROFILE_CONFIRM = "ap:confirm"
CB_PROFILE_CANCEL = "ap:cancel"

# Per-topic output visibility mode
CB_OUTPUT_MODE = "om:"  # om:clean|trace

# Active-turn input routing
CB_INPUT_ROUTE = "ir:"  # ir:steer|queue|interrupt|cancel:<record_id>

# Screenshot control keys
CB_KEYS_PREFIX = "kb:"  # kb:<key_id>:<window>
