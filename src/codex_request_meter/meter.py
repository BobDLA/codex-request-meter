#!/usr/bin/env python3
"""Measure Codex prompt usage, including thread-spawned subagents.

The script is intended to be used as a Codex command hook. Hook input is JSON
on stdin; Stop hooks return a JSON object containing ``systemMessage`` so the
summary can appear in Codex surfaces that render hook output without becoming
model context. An optional desktop notification provides a GUI-visible channel.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable

from .pricing import PriceTable

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None


USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def zero_usage() -> dict[str, int]:
    return {field: 0 for field in USAGE_FIELDS}


def normalize_usage(value: dict[str, Any] | None) -> dict[str, int]:
    """Normalize rollout snake_case and app-server camelCase usage fields."""

    if not isinstance(value, dict):
        return zero_usage()
    result = zero_usage()
    aliases = {
        "input_tokens": ("input_tokens", "inputTokens"),
        "cached_input_tokens": ("cached_input_tokens", "cachedInputTokens"),
        "cache_write_input_tokens": (
            "cache_write_input_tokens",
            "cacheWriteInputTokens",
        ),
        "output_tokens": ("output_tokens", "outputTokens"),
        "reasoning_output_tokens": (
            "reasoning_output_tokens",
            "reasoningOutputTokens",
        ),
        "total_tokens": ("total_tokens", "totalTokens"),
    }
    for field, names in aliases.items():
        for name in names:
            raw = value.get(name)
            if isinstance(raw, (int, float)):
                result[field] = max(0, int(raw))
                break
    return result


def add_usage(*values: dict[str, int]) -> dict[str, int]:
    result = zero_usage()
    for value in values:
        for field in USAGE_FIELDS:
            result[field] += max(0, int(value.get(field, 0)))
    return result


def subtract_usage(end: dict[str, int], start: dict[str, int]) -> dict[str, int]:
    result = zero_usage()
    for field in USAGE_FIELDS:
        result[field] = max(0, int(end.get(field, 0)) - int(start.get(field, 0)))
    return result


def usage_is_zero(value: dict[str, int]) -> bool:
    return all(value.get(field, 0) == 0 for field in USAGE_FIELDS)


def _token_usage_from_event(event: dict[str, Any]) -> dict[str, int] | None:
    if event.get("type") != "event_msg":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    total = info.get("total_token_usage") or info.get("totalTokenUsage")
    return normalize_usage(total)


def read_transcript_usage(path: str | Path | None, retries: int = 4) -> dict[str, int] | None:
    """Return the final cumulative usage in a rollout transcript."""

    if not path:
        return None
    transcript = Path(path)
    for attempt in range(max(1, retries)):
        latest: dict[str, int] | None = None
        try:
            # Token-count events are appended to the rollout. Reading from the
            # end keeps hook latency bounded for long-lived sessions.
            with transcript.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                position = handle.tell()
                buffer = b""
                while position > 0 and latest is None:
                    read_size = min(64 * 1024, position)
                    position -= read_size
                    handle.seek(position)
                    buffer = handle.read(read_size) + buffer
                    lines = buffer.split(b"\n")
                    buffer = lines[0]
                    for raw_line in reversed(lines[1:]):
                        try:
                            event = json.loads(raw_line)
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        usage = _token_usage_from_event(event)
                        if usage is not None:
                            latest = usage
                            break
                if latest is None and buffer:
                    try:
                        usage = _token_usage_from_event(json.loads(buffer))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        usage = None
                    latest = usage
        except (FileNotFoundError, OSError):
            latest = None
        if latest is not None:
            return latest
        if attempt + 1 < retries:
            time.sleep(0.05)
    return None


def count_transcript_llm_calls(
    path: str | Path | None,
    turn_id: str = "",
    baseline: dict[str, int] | None = None,
    final: dict[str, int] | None = None,
    retries: int = 4,
) -> int:
    """Count model responses for one turn in a rollout transcript.

    Newer rollouts emit one ``token_usage_record`` per model response with a
    ``turn_id`` and ``response_id``. Older rollouts only emit cumulative
    ``token_count`` updates, so fall back to counting distinct cumulative totals
    between the turn's baseline and final usage.
    """

    if not path:
        return 0
    transcript = Path(path)
    baseline_total = (
        normalize_usage(baseline)["total_tokens"] if baseline is not None else 0
    )
    final_total = normalize_usage(final)["total_tokens"] if final is not None else None
    for attempt in range(max(1, retries)):
        response_ids: set[str] = set()
        anonymous_responses = 0
        matched_records = 0
        cumulative_totals: set[int] = set()
        try:
            with transcript.open("rb") as handle:
                for raw_line in handle:
                    if (
                        b"token_usage_record" not in raw_line
                        and b"token_count" not in raw_line
                    ):
                        continue
                    try:
                        event = json.loads(raw_line)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "token_usage_record":
                        payload = event.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        record_turn = str(
                            payload.get("turn_id") or payload.get("turnId") or ""
                        )
                        if turn_id and record_turn != turn_id:
                            continue
                        if not turn_id:
                            thread_usage = payload.get("thread_token_usage") or payload.get(
                                "threadTokenUsage"
                            )
                            if isinstance(thread_usage, dict):
                                thread_total = normalize_usage(thread_usage)["total_tokens"]
                                if thread_total <= baseline_total or (
                                    final_total is not None and thread_total > final_total
                                ):
                                    continue
                        matched_records += 1
                        response_id = _path(
                            payload.get("response_id") or payload.get("responseId")
                        )
                        if response_id:
                            response_ids.add(response_id)
                        else:
                            anonymous_responses += 1
                        continue
                    usage = _token_usage_from_event(event)
                    if usage is None:
                        continue
                    total = usage["total_tokens"]
                    if total > baseline_total and (
                        final_total is None or total <= final_total
                    ):
                        cumulative_totals.add(total)
            if matched_records:
                return len(response_ids) + anonymous_responses
            return len(cumulative_totals)
        except (FileNotFoundError, OSError):
            pass
        if attempt + 1 < retries:
            time.sleep(0.05)
    return 0


def _timestamp() -> float:
    return time.time()


def _path(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _notify_desktop(
    message: str,
    *,
    subtitle: str | None = None,
    group: str | None = None,
) -> None:
    """Best-effort display of a completed prompt summary outside the transcript."""

    if sys.platform == "darwin":
        notifier = shutil.which("terminal-notifier")
        if notifier:
            command = [
                notifier,
                "-title",
                "Codex Request Meter",
                "-message",
                message,
            ]
            if subtitle:
                command.extend(["-subtitle", subtitle])
            if group:
                command.extend(["-group", group])
        else:
            body = f"{subtitle} — {message}" if subtitle else message
            command = [
                "/usr/bin/osascript",
                "-e",
                f'display notification {json.dumps(body)} with title "Codex Request Meter"',
            ]
    elif sys.platform.startswith("linux"):
        notifier = shutil.which("notify-send")
        if not notifier:
            return
        body = f"{subtitle} — {message}" if subtitle else message
        command = [notifier, "Codex Request Meter", body]
    else:
        return
    try:
        subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class Ledger:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "events.jsonl"
        self.lock_path = directory / ".lock"

    def _locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        lock = self.lock_path.open("a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        return lock

    def append(self, record: dict[str, Any]) -> None:
        lock = self._locked()
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        lock = self._locked()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(value, dict):
                        records.append(value)
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        return records


def _record_kind(records: Iterable[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [record for record in records if record.get("kind") == kind]


def _find_prompt_start(records: list[dict[str, Any]], session_id: str, turn_id: str) -> dict[str, Any] | None:
    matches = [
        record
        for record in records
        if record.get("kind") == "prompt_start"
        and record.get("session_id") == session_id
        and record.get("turn_id") == turn_id
    ]
    return max(matches, key=lambda record: record.get("timestamp", 0), default=None)


def _record_cost(record: dict[str, Any], pricing: PriceTable) -> float | None:
    usage = normalize_usage(record.get("usage"))
    cost = record.get("cost")
    record_currency = record.get("currency")
    if record_currency is None:
        # Older records only include the currency in their display message.
        amount = str(record.get("message", "")).partition(" tok / ")[2]
        record_currency = amount.partition("  [")[0].rpartition(" ")[0]
    if cost is None and record.get("subagent_count") == 0:
        cost = pricing.estimate(str(record.get("model", "")), usage)
    elif str(record_currency).upper() != pricing.currency.upper():
        cost = None
    return float(cost) if isinstance(cost, (int, float)) else None


def _prompt_complete_session_totals(
    records: list[dict[str, Any]], session_id: str, pricing: PriceTable
) -> tuple[dict[str, int], float | None]:
    session_usage = zero_usage()
    session_cost = 0.0
    session_known = True
    for record in records:
        if record.get("kind") != "prompt_complete" or record.get("session_id") != session_id:
            continue
        usage = normalize_usage(record.get("usage"))
        session_usage = add_usage(session_usage, usage)
        prior_cost = _record_cost(record, pricing)
        if prior_cost is None:
            session_known = False
        else:
            session_cost += prior_cost
    return session_usage, session_cost if session_known else None


def _has_prompt_complete(records: list[dict[str, Any]], session_id: str, turn_id: str) -> dict[str, Any] | None:
    matches = [
        record
        for record in records
        if record.get("kind") == "prompt_complete"
        and record.get("session_id") == session_id
        and record.get("turn_id") == turn_id
    ]
    return max(matches, key=lambda record: record.get("timestamp", 0), default=None)


def _subagent_key(record: dict[str, Any]) -> tuple[str, str]:
    return (str(record.get("agent_transcript_path") or ""), str(record.get("turn_id") or ""))


def _collect_children(
    records: list[dict[str, Any]],
    parent_path: str,
    start: float,
    end: float,
    pricing: PriceTable,
    visited: set[tuple[str, str]],
) -> tuple[dict[str, int], float | None, int, int, bool]:
    direct = [
        record
        for record in records
        if record.get("kind") == "subagent_complete"
        and record.get("parent_transcript_path") == parent_path
        and start <= float(record.get("timestamp", 0)) <= end
    ]
    total = zero_usage()
    total_cost = 0.0
    cost_known = True
    count = 0
    llm_call_count = 0
    for record in direct:
        key = _subagent_key(record)
        if key in visited:
            continue
        visited.add(key)
        usage = normalize_usage(record.get("usage"))
        total = add_usage(total, usage)
        count += 1
        explicit_calls = record.get("llm_call_count")
        if isinstance(explicit_calls, (int, float)) and not isinstance(
            explicit_calls, bool
        ):
            llm_call_count += max(0, int(explicit_calls))
        else:
            child_path = _path(record.get("agent_transcript_path"))
            child_turn = str(record.get("turn_id") or "")
            starts = [
                candidate
                for candidate in records
                if candidate.get("kind") == "subagent_start"
                and candidate.get("transcript_path") == child_path
                and str(candidate.get("turn_id") or "") == child_turn
            ]
            start_record = max(
                starts, key=lambda candidate: candidate.get("timestamp", 0), default=None
            )
            baseline = (
                normalize_usage(start_record.get("baseline"))
                if start_record is not None
                else None
            )
            llm_call_count += count_transcript_llm_calls(
                child_path,
                child_turn,
                baseline,
            )
        child_cost = record.get("cost")
        if child_cost is None:
            child_cost = pricing.estimate(str(record.get("model", "")), usage)
        elif str(record.get("currency", "")).upper() != pricing.currency.upper():
            # An old subagent amount without currency cannot be safely combined.
            child_cost = None
        if isinstance(child_cost, (int, float)):
            total_cost += float(child_cost)
        else:
            cost_known = False
        child_path = record.get("agent_transcript_path")
        if child_path:
            (
                nested_usage,
                nested_cost,
                nested_count,
                nested_llm_calls,
                nested_known,
            ) = _collect_children(records, child_path, start, end, pricing, visited)
            total = add_usage(total, nested_usage)
            count += nested_count
            llm_call_count += nested_llm_calls
            if nested_cost is not None:
                total_cost += nested_cost
            else:
                cost_known = False
            cost_known = cost_known and nested_known
    return total, total_cost if cost_known else None, count, llm_call_count, cost_known


def _format_tokens(value: int) -> str:
    return f"{max(0, int(value)):,}"


def _format_cost(value: float | None, currency: str) -> str:
    return f"{currency} {value:.4f}" if value is not None else f"{currency} n/a"


def _summary_message(
    aggregate: dict[str, int],
    cost: float | None,
    session_usage: dict[str, int],
    session_cost: float | None,
    currency: str,
    subagent_count: int,
    llm_call_count: int,
) -> str:
    return (
        f"Prompt {_format_tokens(aggregate['total_tokens'])} tok / "
        f"{_format_cost(cost, currency)}  ["
        f"in {_format_tokens(aggregate['input_tokens'])} | "
        f"cache {_format_tokens(aggregate['cached_input_tokens'])} | "
        f"out {_format_tokens(aggregate['output_tokens'])} | "
        f"agents {subagent_count} | calls {llm_call_count}]  "
        f"Session {_format_tokens(session_usage['total_tokens'])} tok / "
        f"{_format_cost(session_cost, currency)}"
    )


def _base_record(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "timestamp": _timestamp(),
        "session_id": str(payload.get("session_id", "")),
        "turn_id": str(payload.get("turn_id", "")),
        "model": str(payload.get("model", "")),
    }


def _handle_prompt_submit(payload: dict[str, Any], ledger: Ledger) -> None:
    record = _base_record(payload, "prompt_start")
    record["transcript_path"] = _path(payload.get("transcript_path"))
    record["cwd"] = str(payload.get("cwd") or "")
    record["baseline"] = read_transcript_usage(record["transcript_path"]) or zero_usage()
    ledger.append(record)


def _handle_subagent_start(payload: dict[str, Any], ledger: Ledger) -> None:
    record = _base_record(payload, "subagent_start")
    record["agent_id"] = str(payload.get("agent_id", ""))
    record["agent_type"] = str(payload.get("agent_type", ""))
    record["transcript_path"] = _path(payload.get("transcript_path"))
    record["baseline"] = read_transcript_usage(record["transcript_path"]) or zero_usage()
    ledger.append(record)


def _handle_subagent_stop(payload: dict[str, Any], ledger: Ledger, pricing: PriceTable) -> None:
    records = ledger.read()
    child_path = _path(payload.get("agent_transcript_path"))
    parent_path = _path(payload.get("transcript_path"))
    if not child_path or not parent_path:
        return
    if any(
        record.get("kind") == "subagent_complete"
        and record.get("agent_transcript_path") == child_path
        and record.get("turn_id") == str(payload.get("turn_id", ""))
        for record in records
    ):
        return
    starts = [
        record
        for record in records
        if record.get("kind") == "subagent_start"
        and record.get("transcript_path") == child_path
        and record.get("turn_id") == str(payload.get("turn_id", ""))
    ]
    start_record = max(starts, key=lambda record: record.get("timestamp", 0), default={})
    baseline = start_record.get("baseline", zero_usage())
    final = read_transcript_usage(child_path)
    if final is None:
        return
    record = _base_record(payload, "subagent_complete")
    record["model"] = str(payload.get("model") or start_record.get("model") or "")
    child_baseline = normalize_usage(baseline)
    record.update(
        {
            "parent_transcript_path": parent_path,
            "agent_transcript_path": child_path,
            "agent_id": str(payload.get("agent_id", "")),
            "agent_type": str(payload.get("agent_type", "")),
            "usage": subtract_usage(final, child_baseline),
            "llm_call_count": count_transcript_llm_calls(
                child_path,
                str(payload.get("turn_id", "")),
                child_baseline,
                final,
            ),
        }
    )
    record["cost"] = pricing.estimate(record["model"], record["usage"])
    record["currency"] = pricing.currency
    ledger.append(record)


def _handle_model_request(
    payload: dict[str, Any],
    ledger: Ledger,
    pricing: PriceTable,
    desktop_notification: bool = False,
) -> None:
    """Record one completed (or usage-bearing failed) model response."""

    status = str(payload.get("status") or "completed")
    raw_usage = payload.get("token_usage")
    usage = normalize_usage(raw_usage) if isinstance(raw_usage, dict) else None
    if status == "cancelled":
        return
    if usage is None and status != "completed":
        return
    record = _base_record(payload, "model_call")
    record.update(
        {
            "thread_id": str(payload.get("thread_id") or ""),
            "transcript_path": _path(payload.get("transcript_path")),
            "agent_id": str(payload.get("agent_id") or ""),
            "agent_type": str(payload.get("agent_type") or ""),
            "response_id": str(payload.get("response_id") or payload.get("responseId") or ""),
            "request_id": str(payload.get("request_id") or payload.get("requestId") or ""),
            "attempt_number": payload.get("attempt_number") or payload.get("attemptNumber"),
            "status": status,
            "usage": usage or zero_usage(),
            "cost": pricing.estimate(record["model"], usage or zero_usage()),
            "currency": pricing.currency,
        }
    )
    ledger.append(record)
    if desktop_notification and status == "completed":
        # Imported lazily so the hook module stays importable on its own.
        from .live import TranscriptTracker, build_live_info, format_progress_notification

        records = ledger.read()
        session_id = str(payload.get("session_id") or payload.get("thread_id") or "")
        tracker = TranscriptTracker()
        info = build_live_info(
            records,
            session_id,
            pricing=pricing,
            tracker=tracker,
            prefer_recorded_calls=True,
        )
        if not info.get("has_prompt"):
            thread_id = str(payload.get("thread_id") or "")
            if thread_id and thread_id != session_id:
                alternate = build_live_info(
                    records,
                    thread_id,
                    pricing=pricing,
                    tracker=tracker,
                    prefer_recorded_calls=True,
                )
                if alternate.get("has_prompt"):
                    info = alternate
                    session_id = thread_id
        if info.get("has_prompt"):
            target = info.get("current") or info.get("last")
            if target is not None:
                from .live import format_progress_subtitle

                group = f"codex-request-meter-{session_id}" if session_id else None
                _notify_desktop(
                    format_progress_notification(info),
                    subtitle=format_progress_subtitle(info),
                    group=group,
                )


def _handle_stop(payload: dict[str, Any], ledger: Ledger, pricing: PriceTable) -> str:
    session_id = str(payload.get("session_id", ""))
    turn_id = str(payload.get("turn_id", ""))
    existing = _has_prompt_complete(ledger.read(), session_id, turn_id)
    if existing:
        return str(existing.get("message", "Prompt meter already recorded this turn."))

    records = ledger.read()
    start_record = _find_prompt_start(records, session_id, turn_id)
    transcript_path = _path(payload.get("transcript_path"))
    final = read_transcript_usage(transcript_path)
    if start_record is None or final is None:
        return "Prompt meter: usage unavailable for this turn (Codex continued normally)."

    end = _timestamp()
    start = float(start_record.get("timestamp", end))
    root_baseline = normalize_usage(start_record.get("baseline"))
    root_usage = subtract_usage(final, root_baseline)
    root_llm_calls = count_transcript_llm_calls(
        transcript_path, turn_id, root_baseline, final
    )
    model = str(payload.get("model") or start_record.get("model") or "")
    root_cost = pricing.estimate(model, root_usage)
    (
        child_usage,
        child_cost,
        child_count,
        child_llm_calls,
        child_known,
    ) = _collect_children(records, transcript_path or "", start, end, pricing, set())
    llm_call_count = root_llm_calls + child_llm_calls
    aggregate = add_usage(root_usage, child_usage)
    cost = None if root_cost is None or not child_known else root_cost + (child_cost or 0.0)

    completed = {
        "kind": "prompt_complete",
        "timestamp": end,
        "session_id": session_id,
        "turn_id": turn_id,
        "transcript_path": transcript_path,
        "model": model,
        "usage": aggregate,
        "cost": cost,
        "currency": pricing.currency,
        "subagent_count": child_count,
        "llm_call_count": llm_call_count,
    }
    session_usage, prior_session_cost = _prompt_complete_session_totals(
        records, session_id, pricing
    )
    session_usage = add_usage(session_usage, aggregate)
    session_cost = (
        prior_session_cost + cost
        if prior_session_cost is not None and cost is not None
        else None
    )
    completed["message"] = _summary_message(
        aggregate,
        cost,
        session_usage,
        session_cost,
        pricing.currency,
        child_count,
        llm_call_count,
    )
    ledger.append(completed)
    from .live import project_name_for, session_name_for, write_live_state

    cwd, project_name = project_name_for(transcript_path)

    write_live_state(
        ledger.path.parent,
        {
            "session_id": session_id,
            "session_name": session_name_for(session_id, transcript_path=transcript_path),
            "turn_id": turn_id,
            "project_name": project_name,
            "cwd": cwd,
            "active": False,
            "state": "idle",
            "updated_at": end,
            "started_at": start,
            "elapsed": 0.0,
            "model": model,
            "prompt": {
                "tokens": aggregate["total_tokens"],
                "input_tokens": aggregate["input_tokens"],
                "cached_input_tokens": aggregate["cached_input_tokens"],
                "cache_write_input_tokens": aggregate["cache_write_input_tokens"],
                "output_tokens": aggregate["output_tokens"],
                "cost": cost,
                "currency": pricing.currency,
                "calls": llm_call_count,
                "agents": child_count,
                "live_agents": 0,
            },
            "session": {
                "tokens": session_usage["total_tokens"],
                "cost": session_cost,
                "currency": pricing.currency,
            },
        },
    )
    return completed["message"]


def _spawn_live_monitor(
    payload: dict[str, Any], ledger: Ledger, pricing_path: Path
) -> None:
    session_id = str(payload.get("session_id") or "")
    turn_id = str(payload.get("turn_id") or "")
    if not session_id or not turn_id:
        return
    command = [
        sys.executable,
        "-m",
        "codex_request_meter.live_monitor",
        "--pricing",
        str(pricing_path),
        "--data-dir",
        str(ledger.path.parent),
        "--session",
        session_id,
        "--turn",
        turn_id,
    ]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _ensure_hud(ledger: Ledger) -> None:
    from .hud import hud_binary_path

    binary = hud_binary_path()
    if not binary.exists():
        return
    command = [str(binary), "--state-dir", str(ledger.path.parent / "live")]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pricing", type=Path, required=True)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("CODEX_METER_DATA_DIR", Path.home() / ".codex/request-meter")),
    )
    parser.add_argument(
        "--desktop-notification",
        action="store_true",
        help="Show completed prompt summaries through the desktop notification service.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        event = payload.get("hook_event_name")
        ledger = Ledger(args.data_dir)
        if event == "UserPromptSubmit":
            _handle_prompt_submit(payload, ledger)
            _ensure_hud(ledger)
            if args.desktop_notification:
                _spawn_live_monitor(payload, ledger, args.pricing)
        elif event == "SubagentStart":
            _handle_subagent_start(payload, ledger)
        elif event == "SubagentStop":
            _handle_subagent_stop(payload, ledger, PriceTable.load(args.pricing))
        elif event == "PostModelRequest":
            _handle_model_request(
                payload,
                ledger,
                PriceTable.load(args.pricing),
                desktop_notification=args.desktop_notification,
            )
        elif event == "Stop":
            message = _handle_stop(payload, ledger, PriceTable.load(args.pricing))
            print(json.dumps({"continue": True, "systemMessage": message}))
            if args.desktop_notification:
                session_id = str(payload.get("session_id") or "")
                _notify_desktop(
                    message,
                    group=f"codex-request-meter-{session_id}" if session_id else None,
                )
        return 0
    except Exception as error:  # Hooks must never stop the agent because metering failed.
        if payload.get("hook_event_name") == "Stop" if "payload" in locals() else False:
            message = f"Prompt meter unavailable ({type(error).__name__}); Codex continued normally."
            print(json.dumps({"continue": True, "systemMessage": message}))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
