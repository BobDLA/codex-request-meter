"""Native Codex CLI status line provider (newline-delimited MCP over stdio)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .live import TranscriptTracker, build_live_info, render_statusline_ui
from .meter import Ledger, PriceTable
from . import __version__


URI = "ui://codex-request-meter/footer"
TOOL = {
    "name": "statusline",
    "title": "Codex Request Meter",
    "description": "Show live prompt and session token, cost, call, and subagent counts.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {
            "entrypoints": [{"type": "statusline", "resourceUri": URI}]
        }
    },
}


class StatuslineServer:
    def __init__(self, pricing_path: Path, data_dir: Path) -> None:
        self.pricing_path = pricing_path
        self.ledger = Ledger(data_dir)
        self.tracker = TranscriptTracker()
        self._ledger_signature: tuple[int, int] | None = None
        self._records: list[dict[str, Any]] = []

    def _read_ledger(self) -> list[dict[str, Any]]:
        try:
            stat = self.ledger.path.stat()
        except OSError:
            return []
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature != self._ledger_signature:
            self._records = self.ledger.read()
            self._ledger_signature = signature
        return self._records

    def respond(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "codex-request-meter", "version": __version__},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [TOOL]}
        if method == "tools/call":
            if params.get("name") != TOOL["name"]:
                raise ValueError("Unknown tool name")
            return {
                "content": [{"type": "text", "text": f"The statusline resource is {URI}."}]
            }
        if method == "resources/list":
            return {
                "resources": [
                    {"name": "footer", "uri": URI, "mimeType": "application/json"}
                ]
            }
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read":
            if params.get("uri") != URI:
                raise ValueError("Unknown resource URI")
            meta = params.get("_meta")
            state = (
                meta.get("com.openai/codex-statusline-state")
                if isinstance(meta, dict)
                else None
            )
            state = state if isinstance(state, dict) else {}
            pricing = PriceTable.load(self.pricing_path)
            thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
            session_id = str(thread.get("id") or "")
            info = build_live_info(
                self._read_ledger(),
                session_id,
                state,
                pricing=pricing,
                tracker=self.tracker,
            )
            tree = render_statusline_ui(state, info)
            return {
                "contents": [
                    {
                        "uri": URI,
                        "mimeType": "application/json",
                        "text": json.dumps(tree, ensure_ascii=False),
                    }
                ]
            }
        raise KeyError(method)

    def handle(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"},
            }
        if "id" not in message:
            return None
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            params = message.get("params")
            reply["result"] = self.respond(
                message["method"], params if isinstance(params, dict) else {}
            )
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        return reply


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pricing",
        type=Path,
        default=Path.home() / ".config" / "codex-request-meter" / "pricing.json",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("CODEX_METER_DATA_DIR", Path.home() / ".codex/request-meter")),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    server = StatuslineServer(args.pricing, args.data_dir)
    for raw_line in sys.stdin.buffer:
        if not raw_line.strip():
            continue
        reply: dict[str, Any] | None
        try:
            message = json.loads(raw_line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            reply = server.handle(message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
