"""Launch the native macOS floating HUD companion window."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def hud_binary_path() -> Path:
    override = os.environ.get("CODEX_METER_HUD_BIN")
    if override:
        return Path(override).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    return base / "codex-request-meter" / "CodexMeterHUD"


def main() -> int:
    if sys.platform != "darwin":
        print("The floating HUD is only available on macOS.", file=sys.stderr)
        return 1
    binary = hud_binary_path()
    if not binary.exists():
        print(
            "Floating HUD is not built. Run `codex-request-meter-install --hud` first.",
            file=sys.stderr,
        )
        return 1
    data_dir = Path(
        os.environ.get("CODEX_METER_DATA_DIR", Path.home() / ".codex/request-meter")
    )
    command = [str(binary), "--state-dir", str(data_dir / "live")]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as error:
        print(f"Could not launch floating HUD: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
