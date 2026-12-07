"""Native desktop/TUI menu commands that never run headless (`native_ui_only`, Spec v2 §1.2, P1-C3)."""

from __future__ import annotations

from typing import Tuple

from concile.slash.spec import SlashArgs, SlashCommandSpec


def parse_native_ui(name: str, arg: str) -> SlashArgs:
    return SlashArgs(arg=arg, action="native_ui_only", subcommand=name)


LOGIN = SlashCommandSpec(
    name="login", family="native_ui", execution_kind="native_ui_only", insert="/login",
    parser=parse_native_ui,
    is_control=True,
    native_ui_hint=(
        "Run provider login interactively in your native terminal/host (`codex login`, `claude auth login`, `agy "
        "acp --login`, `opencode acp --login`, `pi auth login`)."
    ),
    help={
        "en": {"usage": "/login", "description": "Interactive provider sign-in — open in native CLI/Desktop UI (not run headless).", "badges": ["Native UI Only"]},
        "zh-TW": {"usage": "/login", "description": "互動式供應商登入 — 請於原生終端機／桌面介面執行（不於無頭模式執行）。", "badges": ["僅限原生介面"]},
        "de": {"usage": "/login", "description": "Interaktive Provider-Anmeldung — in der nativen CLI/Desktop-UI öffnen (nicht headless).", "badges": ["Nur native UI"]},
    },
)

LOGOUT = SlashCommandSpec(
    name="logout", family="native_ui", execution_kind="native_ui_only", insert="/logout",
    parser=parse_native_ui,
    is_control=True,
    native_ui_hint="Sign out via your native host CLI/Desktop UI (`codex logout`, `claude auth logout`, `pi auth logout`).",
    help={
        "en": {"usage": "/logout", "description": "Interactive provider sign-out — open in native CLI/Desktop UI.", "badges": ["Native UI Only"]},
        "zh-TW": {"usage": "/logout", "description": "互動式供應商登出 — 請於原生終端機／桌面介面執行。", "badges": ["僅限原生介面"]},
        "de": {"usage": "/logout", "description": "Interaktive Provider-Abmeldung — in der nativen CLI/Desktop-UI öffnen.", "badges": ["Nur native UI"]},
    },
)

KEYBINDINGS = SlashCommandSpec(
    name="keybindings", family="native_ui", execution_kind="native_ui_only", insert="/keybindings",
    parser=parse_native_ui,
    is_control=True,
    native_ui_hint=(
        "Configure keybindings directly inside Antigravity Desktop, Codex Desktop, Claude Desktop, or terminal "
        "TUI."
    ),
    help={
        "en": {"usage": "/keybindings", "description": "Host keyboard shortcut settings — native Desktop/TUI menu only.", "badges": ["Native UI Only"]},
        "zh-TW": {"usage": "/keybindings", "description": "主機快速鍵設定 — 僅限原生桌面／TUI 選單。", "badges": ["僅限原生介面"]},
        "de": {"usage": "/keybindings", "description": "Tastenkürzel-Einstellungen — nur im nativen Desktop-/TUI-Menü.", "badges": ["Nur native UI"]},
    },
)

CONFIG = SlashCommandSpec(
    name="config", family="native_ui", execution_kind="native_ui_only", insert="/config",
    parser=parse_native_ui,
    is_control=True,
    native_ui_hint=(
        "Open provider config directly in native CLI/Desktop (`pi config`, `~/.codex/config.toml`, "
        "`~/.claude/settings.json`)."
    ),
    help={
        "en": {"usage": "/config", "description": "Provider configuration menu — native Desktop/TUI only.", "badges": ["Native UI Only"]},
        "zh-TW": {"usage": "/config", "description": "供應商設定選單 — 僅限原生桌面／TUI。", "badges": ["僅限原生介面"]},
        "de": {"usage": "/config", "description": "Provider-Konfigurationsmenü — nur in der nativen Desktop-/TUI-Oberfläche.", "badges": ["Nur native UI"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (LOGIN, LOGOUT, KEYBINDINGS, CONFIG)
