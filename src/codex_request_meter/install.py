#!/usr/bin/env python3
"""Install the request meter into the user's global Codex hooks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .pricing import bundled_pricing_path
from .hud import hud_binary_path


EVENTS = ("UserPromptSubmit", "SubagentStart", "SubagentStop", "Stop")
ALL_METER_EVENTS = EVENTS + ("PostModelRequest",)
APP_NAME = "codex-request-meter"
STATUSLINE_SERVER = "codex-request-meter"
STATUSLINE_TOOL = "statusline"


def config_home() -> Path:
    configured = os.environ.get("XDG_CONFIG_HOME")
    return Path(configured) if configured else Path.home() / ".config"


def default_pricing_path() -> Path:
    return config_home() / APP_NAME / "pricing.json"


def ensure_pricing(path: Path) -> Path:
    if path.exists():
        return path
    source = bundled_pricing_path()
    if not source.exists():
        raise SystemExit(f"Bundled pricing file is missing: {source}")
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, path)
    return path


def hook_command(
    pricing: Path | None = None,
    desktop_notification: bool = False,
) -> str:
    command = [
        sys.executable,
        "-m",
        "codex_request_meter.meter",
        "--pricing",
        str(pricing or default_pricing_path()),
    ]
    if desktop_notification:
        command.append("--desktop-notification")
    return shlex.join(command)


def statusline_command_args(pricing: Path | None = None) -> list[str]:
    return [
        sys.executable,
        "-m",
        "codex_request_meter.statusline",
        "--pricing",
        str(pricing or default_pricing_path()),
    ]


def build_hud() -> Path:
    if sys.platform != "darwin":
        raise SystemExit("The floating HUD companion is only available on macOS.")
    source = Path(__file__).resolve().parent / "CodexMeterHUD.swift"
    if not source.exists():
        raise SystemExit(f"Floating HUD source is missing: {source}")
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise SystemExit("swiftc is required to build the floating HUD; install Xcode command line tools.")
    target = hud_binary_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            swiftc,
            "-O",
            "-swift-version",
            "5",
            "-parse-as-library",
            "-framework",
            "AppKit",
            str(source),
            "-o",
            str(target),
        ],
        check=True,
    )
    return target


def is_meter_command(command: object) -> bool:
    return isinstance(command, str) and (
        "scripts/codex_request_meter.py" in command
        or "-m codex_request_meter.meter" in command
    )


def merge_hooks(path: Path, command: str, events: tuple[str, ...] | None = None) -> dict:
    if path.exists():
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise SystemExit(f"Cannot parse existing hooks file {path}: {error}")
    else:
        config = {}
    if not isinstance(config, dict):
        raise SystemExit(f"Existing hooks file {path} must contain a JSON object")
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f"Existing hooks file {path} has a non-object 'hooks' field")
    target_events = tuple(events) if events is not None else EVENTS
    for event in ALL_METER_EVENTS:
        if event in hooks:
            groups = hooks[event]
        elif event in target_events:
            groups = []
            hooks[event] = groups
        else:
            continue
        if not isinstance(groups, list):
            raise SystemExit(f"Existing hooks.{event} must be an array")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            group["hooks"] = [
                handler
                for handler in group["hooks"]
                if not (
                    isinstance(handler, dict)
                    and handler.get("type") == "command"
                    and is_meter_command(handler.get("command"))
                )
            ]
        groups[:] = [
            group
            for group in groups
            if not isinstance(group, dict) or group.get("hooks")
        ]
        if event in target_events:
            handler: dict[str, object] = {
                "type": "command",
                "command": command,
                "timeout": 15,
            }
            if event == "PostModelRequest":
                handler["async"] = True
            already_present = any(
                isinstance(group, dict)
                and any(
                    isinstance(candidate, dict)
                    and candidate.get("type") == "command"
                    and candidate.get("command") == command
                    and candidate.get("async") == handler.get("async")
                    for candidate in group.get("hooks", [])
                )
                for group in groups
            )
            if not already_present:
                groups.append({"hooks": [handler]})
        elif not groups:
            hooks.pop(event, None)
    return config


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: list[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


_TABLE_HEADER = re.compile(r"^\s*\[\[?.+?\]\]?\s*(?:#.*)?$")
_SINGLE_TABLE_HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")


def _section_bounds(lines: list[str], name: str) -> tuple[int, int] | None:
    for index, line in enumerate(lines):
        match = _SINGLE_TABLE_HEADER.match(line)
        if match and match.group(1).strip() == name:
            end = index + 1
            while end < len(lines) and not _TABLE_HEADER.match(lines[end]):
                end += 1
            return index, end
    return None


def _key_pattern(key: str) -> re.Pattern[str]:
    escaped = re.escape(key)
    return re.compile(rf"^\s*(?:{escaped}|\"{escaped}\"|'{escaped}')\s*=")


def _upsert_table_values(
    text: str,
    table: str,
    updates: dict[str, str],
    remove_keys: tuple[str, ...] = (),
) -> str:
    lines = text.splitlines()
    bounds = _section_bounds(lines, table)
    if bounds is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{table}]")
        for key, value in updates.items():
            lines.append(f"{key} = {value}")
        return "\n".join(lines).rstrip("\n") + "\n"
    start, end = bounds
    body = lines[start + 1 : end]
    for key in remove_keys:
        pattern = _key_pattern(key)
        body = [line for line in body if not pattern.match(line)]
    for key, value in updates.items():
        pattern = _key_pattern(key)
        replacement = f"{key} = {value}"
        replaced = False
        new_body: list[str] = []
        for line in body:
            if pattern.match(line):
                if not replaced:
                    new_body.append(replacement)
                    replaced = True
                continue
            new_body.append(line)
        if not replaced:
            insert_at = len(new_body)
            while insert_at > 0 and not new_body[insert_at - 1].strip():
                insert_at -= 1
            new_body.insert(insert_at, replacement)
        body = new_body
    trailing: list[str] = []
    if end < len(lines) and body and body[-1].strip():
        trailing.append("")
    lines[start + 1 : end] = body + trailing
    return "\n".join(lines).rstrip("\n") + "\n"


def merge_codex_config(
    text: str,
    command_args: list[str],
    *,
    server: str = STATUSLINE_SERVER,
    tool: str = STATUSLINE_TOOL,
) -> str:
    """Add and select the status line MCP provider while preserving user config."""

    lines = text.splitlines()
    first_header = next(
        (index for index, line in enumerate(lines) if _TABLE_HEADER.match(line)),
        len(lines),
    )
    top_level = lines[:first_header]
    for line in top_level:
        if re.match(r"^\s*tui(\.|\s*=)", line) or re.match(
            rf"^\s*mcp_servers\s*=.*\b{re.escape(server)}\b", line
        ):
            raise SystemExit(
                "Cannot safely update inline or dotted status line settings in config.toml; "
                "set [mcp_servers.%s] and [tui] status_line_provider manually." % server
            )
    mcp_table = f"mcp_servers.{server}"
    if _section_bounds(lines, mcp_table) is None:
        mcp_parent = _section_bounds(lines, "mcp_servers")
        if mcp_parent is not None:
            start, end = mcp_parent
            if any(
                _key_pattern(server).match(line) for line in lines[start + 1 : end]
            ):
                raise SystemExit(
                    f"Cannot safely update inline mcp_servers.{server} settings in config.toml; "
                    "configure the status line provider manually."
                )
    updated = text
    updated = _upsert_table_values(
        updated,
        "features",
        {"tui_extensions_statusline": "true"},
    )
    updated = _upsert_table_values(
        updated,
        mcp_table,
        {
            "command": _toml_string(command_args[0]),
            "args": _toml_array(command_args[1:]),
        },
        remove_keys=("url", "bearer_token_env_var"),
    )
    updated = _upsert_table_values(
        updated,
        "tui",
        {
            "status_line_provider": "{ server = %s, tool = %s }"
            % (_toml_string(server), _toml_string(tool))
        },
    )
    try:
        import tomllib

        tomllib.loads(updated)
    except ImportError:
        pass
    except Exception as error:  # pragma: no cover - protects unusual user configs
        raise SystemExit(f"Refusing to write invalid config.toml: {error}")
    return updated


def write_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--pricing", type=Path)
    parser.add_argument("--codex-home", type=Path)
    parser.add_argument("--desktop-notification", action="store_true")
    parser.add_argument(
        "--live-notification",
        action="store_true",
        help="Compatibility alias that enables --desktop-notification.",
    )
    parser.add_argument(
        "--statusline",
        action="store_true",
        help="Register and select the native Codex CLI status line provider.",
    )
    parser.add_argument(
        "--hud",
        action="store_true",
        help="Build the native macOS floating HUD companion window.",
    )
    args = parser.parse_args()
    pricing = args.pricing or default_pricing_path()
    if not args.dry_run:
        ensure_pricing(pricing)
    codex_home = args.codex_home or Path(
        os.environ.get("CODEX_HOME", Path.home() / ".codex")
    )
    path = codex_home / "hooks.json"
    desktop_notification = args.desktop_notification or args.live_notification
    command = hook_command(pricing, desktop_notification=desktop_notification)
    merged = merge_hooks(path, command, events=EVENTS)
    config_path = codex_home / "config.toml"
    existing_config = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    merged_config = (
        merge_codex_config(existing_config, statusline_command_args(pricing))
        if args.statusline
        else existing_config
    )
    if args.dry_run:
        print(json.dumps(merged, ensure_ascii=False, indent=2))
        if args.statusline:
            print(f"\n--- {config_path} ---")
            print(merged_config, end="")
        if args.hud:
            print(f"\nFloating HUD would be built at {hud_binary_path()}")
    else:
        write_atomic(path, merged)
        print(f"Installed Codex request meter hooks in {path}")
        if args.statusline:
            if merged_config != existing_config:
                write_text_atomic(config_path, merged_config)
            print(f"Installed Codex request meter status line provider in {config_path}")
            print("Restart Codex and select 'Codex Request Meter' in /statusline if needed.")
        if args.hud:
            hud_path = build_hud()
            print(f"Built macOS floating HUD at {hud_path}")
            print("Run `codex-request-meter-hud`, or send a new prompt to launch it automatically.")
        print(f"Using pricing table {pricing}")
        print("Start a new Codex session and approve the hook trust prompt if shown.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
