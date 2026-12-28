"""Background live progress notifier started by the prompt hook."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .live import (
    TranscriptTracker,
    build_live_info,
    clear_live_state,
    format_progress_notification,
    format_progress_subtitle,
    live_state_payload,
    transcript_turn_finished,
    write_live_state,
)
from .meter import (
    Ledger,
    PriceTable,
    _notify_desktop,
    zero_usage,
)


def _log_error(path: Path, message: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"timestamp": time.time(), "error": message}, ensure_ascii=False)
                + "\n"
            )
    except OSError:
        pass


def run_monitor(
    pricing_path: Path,
    data_dir: Path,
    session_id: str,
    turn_id: str,
    *,
    interval: float = 2.0,
    max_duration: float = 4 * 3600,
    now_fn=time.time,
    sleep_fn=time.sleep,
    notify_fn=_notify_desktop,
) -> int:
    ledger = Ledger(data_dir)
    tracker = TranscriptTracker()
    log_path = data_dir / "live-monitor.log"
    group = f"codex-request-meter-{session_id}" if session_id else None
    has_group_notifier = sys.platform == "darwin" and shutil.which("terminal-notifier") is not None
    min_notify_interval = 0.0 if has_group_notifier else 15.0
    last_signature: tuple[Any, ...] | None = None
    last_notify = 0.0
    launched_at = now_fn()
    ledger_signature: tuple[int, int] | None = None
    records: list[dict[str, Any]] = []
    while True:
        now = now_fn()
        try:
            stat = ledger.path.stat()
        except OSError:
            stat = None
        if stat is not None:
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature != ledger_signature:
                records = ledger.read()
                ledger_signature = signature
        starts = [
            record
            for record in records
            if record.get("kind") == "prompt_start"
            and str(record.get("session_id") or "") == session_id
            and str(record.get("turn_id") or "") == turn_id
        ]
        start_record = max(
            starts, key=lambda record: float(record.get("timestamp", 0)), default=None
        )
        if start_record is None:
            if now - launched_at > 15:
                return 0
            sleep_fn(interval)
            continue
        start_time = float(start_record.get("timestamp", 0))
        if any(
            record.get("kind") == "prompt_complete"
            and str(record.get("session_id") or "") == session_id
            and str(record.get("turn_id") or "") == turn_id
            and float(record.get("timestamp", 0)) >= start_time
            for record in records
        ):
            clear_live_state(data_dir, session_id, turn_id)
            return 0
        if transcript_turn_finished(start_record.get("transcript_path"), turn_id):
            clear_live_state(data_dir, session_id, turn_id)
            return 0
        if any(
            record.get("kind") == "prompt_start"
            and str(record.get("session_id") or "") == session_id
            and str(record.get("turn_id") or "") != turn_id
            and float(record.get("timestamp", 0)) > start_time
            for record in records
        ):
            clear_live_state(data_dir, session_id, turn_id)
            return 0
        if now - start_time > max_duration:
            clear_live_state(data_dir, session_id, turn_id)
            return 0
        try:
            pricing = PriceTable.load(pricing_path)
            info = build_live_info(
                records,
                session_id,
                {"thread": {"id": session_id, "agent": {"state": "working"}}},
                pricing=pricing,
                tracker=tracker,
                now=now,
            )
        except Exception as error:  # Keep the background monitor best-effort.
            _log_error(log_path, f"{type(error).__name__}: {error}")
            sleep_fn(interval)
            continue
        if not info.get("active"):
            clear_live_state(data_dir, session_id, turn_id)
            return 0
        write_live_state(data_dir, live_state_payload(info, session_id, turn_id, now))
        target = info.get("current")
        if isinstance(target, dict):
            calls = int(target.get("llm_call_count") or 0)
            usage = target.get("usage") or zero_usage()
            agents = int(target.get("subagent_count") or 0)
            live_agents = int(target.get("live_subagent_count") or 0)
            cost = target.get("cost")
            signature = (
                calls,
                usage["total_tokens"],
                agents,
                live_agents,
                round(float(cost), 6) if isinstance(cost, (int, float)) else None,
            )
            if (
                calls > 0
                and signature != last_signature
                and (last_signature is None or now - last_notify >= min_notify_interval)
            ):
                try:
                    notify_fn(
                        format_progress_notification(info),
                        subtitle=format_progress_subtitle(info),
                        group=group,
                    )
                    last_signature = signature
                    last_notify = now
                except Exception as error:
                    _log_error(log_path, f"notify {type(error).__name__}: {error}")
        sleep_fn(interval)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pricing", type=Path, required=True)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("CODEX_METER_DATA_DIR", Path.home() / ".codex/request-meter")),
    )
    parser.add_argument("--session", required=True)
    parser.add_argument("--turn", required=True)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--max-duration", type=float, default=4 * 3600)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return run_monitor(
        args.pricing,
        args.data_dir,
        args.session,
        args.turn,
        interval=max(0.2, args.interval),
        max_duration=max(1.0, args.max_duration),
    )


if __name__ == "__main__":
    raise SystemExit(main())
