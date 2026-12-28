"""Real-time prompt and session usage derived from the ledger and transcripts."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .meter import (
    PriceTable,
    _format_cost,
    _format_tokens,
    _prompt_complete_session_totals,
    _record_cost,
    add_usage,
    normalize_usage,
    subtract_usage,
    usage_is_zero,
    zero_usage,
)


_SESSION_NAMES_CACHE: tuple[tuple[str, int, int] | None, dict[str, str]] = (None, {})
_TRANSCRIPT_TITLE_CACHE: dict[str, str] = {}
_TRANSCRIPT_CWD_CACHE: dict[str, str] = {}


def load_session_names(codex_home: str | Path | None = None) -> dict[str, str]:
    global _SESSION_NAMES_CACHE
    if codex_home is None:
        codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    path = Path(codex_home).expanduser() / "session_index.jsonl"
    try:
        stat = path.stat()
    except OSError:
        return {}
    signature = (str(path), stat.st_mtime_ns, stat.st_size)
    if _SESSION_NAMES_CACHE[0] == signature:
        return _SESSION_NAMES_CACHE[1]
    names: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                session_id = str(entry.get("id") or "")
                thread_name = str(entry.get("thread_name") or "").strip()
                if session_id and thread_name:
                    names[session_id] = thread_name
    except OSError:
        names = {}
    _SESSION_NAMES_CACHE = (signature, names)
    return names


def _transcript_title(path: str | Path | None) -> str:
    if not path:
        return ""
    key = str(path)
    cached = _TRANSCRIPT_TITLE_CACHE.get(key)
    if cached:
        return cached
    try:
        handle = Path(key).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return ""
    title = ""
    with handle:
        for index, line in enumerate(handle):
            if index > 400:
                break
            if "response_item" not in line or "input_text" not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload") if isinstance(event, dict) else None
            if not isinstance(payload, dict) or payload.get("type") != "message":
                continue
            if payload.get("role") != "user":
                continue
            content = payload.get("content")
            if not isinstance(content, list):
                continue
            pieces = [
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "input_text"
            ]
            raw = "\n".join(piece for piece in pieces if piece).strip()
            if not raw:
                continue
            if "## My request:" in raw:
                raw = raw.split("## My request:", 1)[1].strip()
            else:
                match = re.search(r"##\s*(?:My request|用户请求|我的请求)\s*[:：]", raw)
                if match:
                    raw = raw[match.end() :].strip()
            lowered = raw.lower()
            if (
                not raw
                or "agents.md instructions" in lowered
                or "<environment_context>" in lowered
                or "<instructions>" in lowered
                or "distinguish instructions in attached documents" in lowered
            ):
                continue
            text_value = re.sub(r"\s+", " ", raw).strip().lstrip("@").strip()
            if not text_value:
                continue
            title = text_value if len(text_value) <= 60 else text_value[:59].rstrip() + "…"
            break
    if title:
        _TRANSCRIPT_TITLE_CACHE[key] = title
    return title


def session_name_for(
    session_id: str,
    codex_home: str | Path | None = None,
    transcript_path: str | Path | None = None,
) -> str:
    name = load_session_names(codex_home).get(str(session_id), "")
    if name:
        return name
    return _transcript_title(transcript_path)


def _transcript_cwd(path: str | Path | None) -> str:
    if not path:
        return ""
    key = str(path)
    if key in _TRANSCRIPT_CWD_CACHE:
        return _TRANSCRIPT_CWD_CACHE[key]
    cwd = ""
    try:
        with Path(key).open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index > 40:
                    break
                if '"session_meta"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = event.get("payload") if isinstance(event, dict) else None
                if isinstance(payload, dict):
                    cwd = str(payload.get("cwd") or "")
                    break
    except OSError:
        return ""
    if cwd:
        _TRANSCRIPT_CWD_CACHE[key] = cwd
    return cwd


def project_name_for(
    transcript_path: str | Path | None, cwd: str | None = None
) -> tuple[str, str]:
    resolved = str(cwd or "") or _transcript_cwd(transcript_path)
    if not resolved:
        return "", ""
    return resolved, Path(resolved).name or resolved


class _TurnState:
    __slots__ = ("responses", "anonymous", "cumulative", "model")

    def __init__(self) -> None:
        self.responses: dict[str, tuple[str, dict[str, int]]] = {}
        self.anonymous: list[tuple[str, dict[str, int]]] = []
        self.cumulative: dict[str, int] | None = None
        self.model = ""


class _FileState:
    __slots__ = (
        "offset",
        "inode",
        "buffer",
        "turns",
        "saw_records",
        "latest_total",
        "totals",
    )

    def __init__(self, inode: int) -> None:
        self.offset = 0
        self.inode = inode
        self.buffer = b""
        self.turns: dict[str, _TurnState] = {}
        self.saw_records = False
        self.latest_total: dict[str, int] | None = None
        self.totals: set[int] = set()


class TranscriptTracker:
    """Incrementally follow rollout transcripts without rescanning from byte zero."""

    def __init__(self) -> None:
        self._files: dict[str, _FileState] = {}

    def turn_summary(
        self,
        path: str | Path | None,
        turn_id: str,
        baseline: dict[str, int] | None = None,
        fallback_model: str = "",
    ) -> dict[str, Any]:
        state = self._scan(path)
        turn = state.turns.get(str(turn_id)) if turn_id else None
        if turn is not None and (turn.responses or turn.anonymous or turn.cumulative is not None):
            total = zero_usage()
            by_model: list[tuple[str, dict[str, int]]] = []
            for model, usage in list(turn.responses.values()) + turn.anonymous:
                total = add_usage(total, usage)
                if not usage_is_zero(usage):
                    by_model.append((model, usage))
            if usage_is_zero(total) and turn.cumulative is not None:
                total = turn.cumulative
                by_model = [(turn.model or fallback_model, turn.cumulative)]
            return {
                "usage": total,
                "llm_call_count": len(turn.responses) + len(turn.anonymous),
                "by_model": by_model,
                "model": turn.model or fallback_model,
                "source": "records",
            }
        if state.saw_records:
            return {
                "usage": zero_usage(),
                "llm_call_count": 0,
                "by_model": [],
                "model": fallback_model,
                "source": "records",
            }
        if state.latest_total is None:
            return {
                "usage": zero_usage(),
                "llm_call_count": 0,
                "by_model": [],
                "model": fallback_model,
                "source": "none",
            }
        base = normalize_usage(baseline)
        usage = subtract_usage(state.latest_total, base)
        base_total = base["total_tokens"]
        final_total = state.latest_total["total_tokens"]
        calls = len({value for value in state.totals if base_total < value <= final_total})
        return {
            "usage": usage,
            "llm_call_count": calls,
            "by_model": [],
            "model": fallback_model,
            "source": "token_count",
        }

    def _scan(self, path: str | Path | None) -> _FileState:
        if not path:
            return _FileState(0)
        key = str(path)
        try:
            stat = os.stat(key)
        except OSError:
            return _FileState(0)
        state = self._files.get(key)
        if state is None or state.inode != stat.st_ino or stat.st_size < state.offset:
            state = _FileState(stat.st_ino)
            self._files[key] = state
        if stat.st_size > state.offset:
            try:
                with open(key, "rb") as handle:
                    handle.seek(state.offset)
                    chunk = handle.read()
                    state.offset = handle.tell()
            except OSError:
                return state
            data = state.buffer + chunk
            lines = data.split(b"\n")
            state.buffer = lines.pop()
            for line in lines:
                self._consume_line(state, line)
            if state.buffer:
                try:
                    event = json.loads(state.buffer)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                else:
                    self._consume_event(state, event)
                    state.buffer = b""
        return state

    def _consume_line(self, state: _FileState, raw_line: bytes) -> None:
        if b"token_usage_record" not in raw_line and b'"token_count"' not in raw_line:
            return
        try:
            event = json.loads(raw_line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        self._consume_event(state, event)

    def _consume_event(self, state: _FileState, event: Any) -> None:
        if not isinstance(event, dict):
            return
        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        if event_type == "token_usage_record":
            turn_id = str(payload.get("turn_id") or payload.get("turnId") or "")
            state.saw_records = True
            turn = state.turns.get(turn_id)
            if turn is None:
                if len(state.turns) >= 64:
                    oldest = next(iter(state.turns))
                    if oldest != turn_id:
                        state.turns.pop(oldest, None)
                turn = _TurnState()
                state.turns[turn_id] = turn
            raw_usage = payload.get("usage")
            usage = normalize_usage(raw_usage) if isinstance(raw_usage, dict) else zero_usage()
            model = str(payload.get("model") or "")
            response_id = str(payload.get("response_id") or payload.get("responseId") or "")
            if response_id:
                turn.responses[response_id] = (model, usage)
            else:
                turn.anonymous.append((model, usage))
            turn_usage = payload.get("turn_token_usage") or payload.get("turnTokenUsage")
            if isinstance(turn_usage, dict):
                turn.cumulative = normalize_usage(turn_usage)
            if model:
                turn.model = model
            return
        if event_type != "event_msg" or payload.get("type") != "token_count":
            return
        info = payload.get("info")
        if not isinstance(info, dict):
            return
        total = info.get("total_token_usage") or info.get("totalTokenUsage")
        if isinstance(total, dict):
            state.latest_total = normalize_usage(total)
            state.totals.add(state.latest_total["total_tokens"])


def _aggregate_call_records(
    records: list[dict[str, Any]], pricing: PriceTable
) -> dict[str, Any]:
    seen: set[tuple[str, ...]] = set()
    total = zero_usage()
    cost = 0.0
    known = True
    calls = 0
    model = ""
    for record in sorted(records, key=lambda item: float(item.get("timestamp", 0))):
        status = str(record.get("status") or "completed")
        usage = normalize_usage(record.get("usage"))
        if status != "completed" and usage_is_zero(usage):
            continue
        response_id = str(record.get("response_id") or "")
        if response_id:
            key = (str(record.get("turn_id") or ""), response_id)
        else:
            key = (
                str(record.get("timestamp") or ""),
                str(record.get("model") or ""),
                str(usage["total_tokens"]),
            )
        if key in seen:
            continue
        seen.add(key)
        calls += 1
        total = add_usage(total, usage)
        record_model = str(record.get("model") or "")
        if record_model:
            model = record_model
        if usage_is_zero(usage):
            continue
        estimate = pricing.estimate(record_model, usage)
        if estimate is None:
            known = False
        else:
            cost += estimate
    return {
        "usage": total,
        "cost": cost if known else None,
        "llm_call_count": calls,
        "model": model,
        "source": "model_call" if calls else "none",
    }


def _cost_from_turn_summary(
    summary: dict[str, Any], fallback_model: str, pricing: PriceTable
) -> float | None:
    total = summary.get("usage") or zero_usage()
    if usage_is_zero(total):
        return 0.0
    by_model = summary.get("by_model") or []
    if not by_model:
        return pricing.estimate(summary.get("model") or fallback_model, total)
    cost = 0.0
    for model, usage in by_model:
        if usage_is_zero(usage):
            continue
        estimate = pricing.estimate(model or fallback_model, usage)
        if estimate is None:
            return None
        cost += estimate
    return cost


def _root_call_records(
    records: list[dict[str, Any]],
    session_id: str,
    turn_id: str,
    start_time: float,
    now: float,
) -> list[dict[str, Any]]:
    result = []
    for record in records:
        if record.get("kind") != "model_call":
            continue
        timestamp = float(record.get("timestamp", 0))
        if timestamp < start_time - 0.05 or timestamp > now + 5:
            continue
        if record.get("agent_id"):
            continue
        if str(record.get("turn_id") or "") != str(turn_id):
            continue
        record_session = str(record.get("session_id") or "")
        if record_session and session_id and record_session != session_id:
            continue
        result.append(record)
    return result


def _agent_call_records(
    records: list[dict[str, Any]],
    start_record: dict[str, Any],
    root_turn_id: str,
    now: float,
) -> list[dict[str, Any]]:
    agent_id = str(start_record.get("agent_id") or "")
    child_turn = str(start_record.get("turn_id") or "")
    start_time = float(start_record.get("timestamp", 0))
    result = []
    for record in records:
        if record.get("kind") != "model_call":
            continue
        timestamp = float(record.get("timestamp", 0))
        if timestamp < start_time - 0.05 or timestamp > now + 5:
            continue
        record_agent = str(record.get("agent_id") or "")
        record_turn = str(record.get("turn_id") or "")
        if agent_id and record_agent == agent_id:
            result.append(record)
            continue
        if child_turn and record_turn == child_turn and record_agent in ("", agent_id):
            if child_turn == root_turn_id and not record_agent:
                continue
            result.append(record)
    return result


def _subagent_records(
    records: list[dict[str, Any]], start_record: dict[str, Any]
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    session_id = str(start_record.get("session_id") or "")
    start_time = float(start_record.get("timestamp", 0))
    root_path = str(start_record.get("transcript_path") or "")
    starts: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        if record.get("kind") != "subagent_start":
            continue
        timestamp = float(record.get("timestamp", 0))
        if timestamp < start_time - 1.0:
            continue
        record_session = str(record.get("session_id") or "")
        if session_id and record_session and record_session != session_id:
            continue
        path = str(record.get("transcript_path") or "")
        if not path:
            continue
        key = (path, str(record.get("turn_id") or ""))
        existing = starts.get(key)
        if existing is None or timestamp < float(existing.get("timestamp", 0)):
            starts[key] = record
    candidates = [
        record
        for record in records
        if record.get("kind") == "subagent_complete"
        and float(record.get("timestamp", 0)) >= start_time - 1.0
    ]
    known_paths = {root_path} if root_path else set()
    completes: dict[tuple[str, str], dict[str, Any]] = {}
    changed = True
    while changed:
        changed = False
        for record in candidates:
            path = str(record.get("agent_transcript_path") or "")
            if not path:
                continue
            key = (path, str(record.get("turn_id") or ""))
            if key in completes:
                continue
            parent = str(record.get("parent_transcript_path") or "")
            if parent in known_paths:
                completes[key] = record
                known_paths.add(path)
                changed = True
    for record in candidates:
        path = str(record.get("agent_transcript_path") or "")
        if not path:
            continue
        key = (path, str(record.get("turn_id") or ""))
        if key in completes:
            continue
        record_session = str(record.get("session_id") or "")
        if not session_id or not record_session or record_session == session_id:
            completes[key] = record
            known_paths.add(path)
    return starts, completes


def _completed_subagent_metrics(
    complete: dict[str, Any],
    start_record: dict[str, Any] | None,
    pricing: PriceTable,
) -> dict[str, Any]:
    usage = normalize_usage(complete.get("usage"))
    calls = complete.get("llm_call_count")
    if not isinstance(calls, (int, float)) or isinstance(calls, bool):
        baseline = normalize_usage(
            start_record.get("baseline") if isinstance(start_record, dict) else None
        )
        from .meter import count_transcript_llm_calls

        calls = count_transcript_llm_calls(
            str(complete.get("agent_transcript_path") or ""),
            str(complete.get("turn_id") or ""),
            baseline,
        )
    else:
        calls = max(0, int(calls))
    model = str(
        complete.get("model")
        or (start_record.get("model") if isinstance(start_record, dict) else "")
        or ""
    )
    cost = complete.get("cost")
    if cost is None:
        cost = pricing.estimate(model, usage) if not usage_is_zero(usage) else 0.0
    elif str(complete.get("currency", "")).upper() != pricing.currency.upper():
        cost = None
    if not isinstance(cost, (int, float)):
        cost = None
    return {
        "usage": usage,
        "cost": float(cost) if cost is not None else None,
        "llm_call_count": calls,
        "model": model,
    }


def _live_subagents(
    records: list[dict[str, Any]],
    start_record: dict[str, Any],
    pricing: PriceTable,
    tracker: TranscriptTracker,
    now: float,
    prefer_recorded_calls: bool = False,
) -> dict[str, Any]:
    starts, completes = _subagent_records(records, start_record)
    root_turn_id = str(start_record.get("turn_id") or "")
    usage = zero_usage()
    cost = 0.0
    known = True
    count = 0
    live_count = 0
    calls = 0
    model = ""
    handled: set[tuple[str, str]] = set()
    for key, agent_start in starts.items():
        handled.add(key)
        count += 1
        complete = completes.get(key)
        if complete is not None:
            metrics = _completed_subagent_metrics(complete, agent_start, pricing)
        else:
            live_count += 1
            agent_records = _agent_call_records(records, agent_start, root_turn_id, now)
            aggregated = _aggregate_call_records(agent_records, pricing) if agent_records else None
            summary = None
            fallback_model = str(agent_start.get("model") or "")
            if not prefer_recorded_calls:
                summary = tracker.turn_summary(
                    agent_start.get("transcript_path"),
                    str(agent_start.get("turn_id") or ""),
                    agent_start.get("baseline"),
                    fallback_model,
                )
            if (
                aggregated is not None
                and aggregated["llm_call_count"] > 0
                and (
                    summary is None
                    or summary["llm_call_count"] <= aggregated["llm_call_count"]
                )
            ):
                metrics = {
                    "usage": aggregated["usage"],
                    "cost": aggregated["cost"],
                    "llm_call_count": aggregated["llm_call_count"],
                    "model": aggregated["model"] or str(agent_start.get("model") or ""),
                }
            elif summary is not None:
                metrics = {
                    "usage": summary["usage"],
                    "cost": _cost_from_turn_summary(summary, fallback_model, pricing),
                    "llm_call_count": summary["llm_call_count"],
                    "model": summary["model"] or fallback_model,
                }
            else:
                metrics = {
                    "usage": zero_usage(),
                    "cost": 0.0,
                    "llm_call_count": 0,
                    "model": fallback_model,
                }
        usage = add_usage(usage, metrics["usage"])
        calls += int(metrics["llm_call_count"])
        if metrics["model"]:
            model = metrics["model"]
        if metrics["cost"] is None:
            if not usage_is_zero(metrics["usage"]):
                known = False
        else:
            cost += float(metrics["cost"])
    for key, complete in completes.items():
        if key in handled:
            continue
        count += 1
        metrics = _completed_subagent_metrics(complete, None, pricing)
        usage = add_usage(usage, metrics["usage"])
        calls += int(metrics["llm_call_count"])
        if metrics["model"]:
            model = metrics["model"]
        if metrics["cost"] is None:
            if not usage_is_zero(metrics["usage"]):
                known = False
        else:
            cost += float(metrics["cost"])
    return {
        "usage": usage,
        "cost": cost if known else None,
        "llm_call_count": calls,
        "subagent_count": count,
        "live_subagent_count": live_count,
        "model": model,
    }


def _root_live(
    records: list[dict[str, Any]],
    start_record: dict[str, Any],
    pricing: PriceTable,
    tracker: TranscriptTracker,
    session_id: str,
    now: float,
    prefer_recorded_calls: bool = False,
) -> dict[str, Any]:
    turn_id = str(start_record.get("turn_id") or "")
    start_time = float(start_record.get("timestamp", 0))
    fallback_model = str(start_record.get("model") or "")
    call_records = _root_call_records(records, session_id, turn_id, start_time, now)
    aggregated = _aggregate_call_records(call_records, pricing) if call_records else None
    summary = None
    if not prefer_recorded_calls:
        summary = tracker.turn_summary(
            start_record.get("transcript_path"),
            turn_id,
            start_record.get("baseline"),
            fallback_model,
        )
    if (
        aggregated is not None
        and aggregated["llm_call_count"] > 0
        and (
            summary is None
            or summary["llm_call_count"] <= aggregated["llm_call_count"]
        )
    ):
        return {
            "usage": aggregated["usage"],
            "cost": aggregated["cost"],
            "llm_call_count": aggregated["llm_call_count"],
            "model": aggregated["model"] or fallback_model,
        }
    if summary is None:
        return {
            "usage": zero_usage(),
            "cost": 0.0,
            "llm_call_count": 0,
            "model": fallback_model,
        }
    return {
        "usage": summary["usage"],
        "cost": _cost_from_turn_summary(summary, fallback_model, pricing),
        "llm_call_count": summary["llm_call_count"],
        "model": summary["model"] or fallback_model,
    }


def _metrics_from_complete(record: dict[str, Any], pricing: PriceTable) -> dict[str, Any]:
    calls = record.get("llm_call_count")
    agents = record.get("subagent_count")
    return {
        "usage": normalize_usage(record.get("usage")),
        "cost": _record_cost(record, pricing),
        "currency": pricing.currency,
        "llm_call_count": int(calls) if isinstance(calls, (int, float)) and not isinstance(calls, bool) else 0,
        "subagent_count": int(agents) if isinstance(agents, (int, float)) and not isinstance(agents, bool) else 0,
        "live_subagent_count": 0,
        "model": str(record.get("model") or ""),
    }


def _snapshot_session_metrics(state: dict[str, Any], pricing: PriceTable) -> tuple[dict[str, int] | None, float | None]:
    thread = state.get("thread") if isinstance(state, dict) else None
    if not isinstance(thread, dict):
        return None, None
    usage = thread.get("usage")
    if not isinstance(usage, dict):
        return None, None
    total = usage.get("total")
    if not isinstance(total, dict):
        return None, None

    def number(value: Any) -> int:
        return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    cache_read = number(total.get("cache_read_input_tokens"))
    cache_write = number(total.get("cache_write_input_tokens"))
    other_input = number(total.get("other_input_tokens"))
    total_input = number(total.get("total_input_tokens"))
    output = number(total.get("output_tokens"))
    input_tokens = total_input if total_input else cache_read + cache_write + other_input
    normalized = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "total_tokens": input_tokens + output,
    }
    cost = usage.get("cost")
    total_cost = cost.get("total_cost_usd") if isinstance(cost, dict) else None
    if not isinstance(total_cost, (int, float)) or isinstance(total_cost, bool):
        total_cost = None
    elif pricing.currency.upper() != "USD":
        total_cost = None
    return normalized, float(total_cost) if total_cost is not None else None


def build_live_info(
    records: list[dict[str, Any]],
    session_id: str,
    state: dict[str, Any] | None = None,
    *,
    pricing: PriceTable,
    tracker: TranscriptTracker | None = None,
    now: float | None = None,
    prefer_recorded_calls: bool = False,
) -> dict[str, Any]:
    """Combine completed ledger turns with the active turn's live transcript."""

    state = state if isinstance(state, dict) else {}
    tracker = tracker or TranscriptTracker()
    now = time.time() if now is None else now
    thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
    agent = thread.get("agent") if isinstance(thread.get("agent"), dict) else {}
    snapshot_state = str(agent.get("state") or "")
    starts = [
        record
        for record in records
        if record.get("kind") == "prompt_start" and str(record.get("session_id") or "") == session_id
    ]
    start_record = max(starts, key=lambda record: float(record.get("timestamp", 0)), default=None)
    completes = [
        record
        for record in records
        if record.get("kind") == "prompt_complete" and str(record.get("session_id") or "") == session_id
    ]
    latest_complete = max(completes, key=lambda record: float(record.get("timestamp", 0)), default=None)
    active = False
    elapsed = 0.0
    current: dict[str, Any] | None = None
    last: dict[str, Any] | None = None
    if start_record is not None:
        start_time = float(start_record.get("timestamp", 0))
        matching_complete = next(
            (
                record
                for record in sorted(completes, key=lambda item: float(item.get("timestamp", 0)), reverse=True)
                if str(record.get("turn_id") or "") == str(start_record.get("turn_id") or "")
                and float(record.get("timestamp", 0)) >= start_time
            ),
            None,
        )
        if matching_complete is not None:
            last = _metrics_from_complete(matching_complete, pricing)
            current = last
        else:
            active = True
            elapsed = max(0.0, now - start_time)
            root = _root_live(
                records,
                start_record,
                pricing,
                tracker,
                session_id,
                now,
                prefer_recorded_calls=prefer_recorded_calls,
            )
            subagents = _live_subagents(
                records,
                start_record,
                pricing,
                tracker,
                now,
                prefer_recorded_calls=prefer_recorded_calls,
            )
            usage = add_usage(root["usage"], subagents["usage"])
            cost = (
                root["cost"] + subagents["cost"]
                if root["cost"] is not None and subagents["cost"] is not None
                else None
            )
            current = {
                "usage": usage,
                "cost": cost,
                "currency": pricing.currency,
                "llm_call_count": int(root["llm_call_count"] + subagents["llm_call_count"]),
                "subagent_count": int(subagents["subagent_count"]),
                "live_subagent_count": int(subagents["live_subagent_count"]),
                "model": root["model"] or subagents["model"] or str(start_record.get("model") or ""),
            }
    elif latest_complete is not None:
        last = _metrics_from_complete(latest_complete, pricing)
        current = last
    prior_usage, prior_cost = _prompt_complete_session_totals(records, session_id, pricing)
    session_usage = prior_usage
    session_cost = prior_cost
    if active and current is not None:
        session_usage = add_usage(session_usage, current["usage"])
        session_cost = (
            session_cost + current["cost"]
            if session_cost is not None and current["cost"] is not None
            else None
        )
    if start_record is None and last is None:
        snapshot_usage, snapshot_cost = _snapshot_session_metrics(state, pricing)
        if snapshot_usage is not None:
            session_usage = snapshot_usage
            session_cost = snapshot_cost
    model_info = thread.get("model") if isinstance(thread.get("model"), dict) else {}
    fallback_model = str(model_info.get("id") or model_info.get("display_name") or "")
    prompt_record = start_record or latest_complete or {}
    transcript_path = str(prompt_record.get("transcript_path") or "")
    cwd, project_name = project_name_for(transcript_path, str(prompt_record.get("cwd") or ""))
    return {
        "has_prompt": start_record is not None or last is not None,
        "active": active,
        "state": snapshot_state or ("working" if active else "ready"),
        "elapsed": elapsed,
        "current": current,
        "last": last,
        "session": {
            "usage": session_usage,
            "cost": session_cost,
            "currency": pricing.currency,
        },
        "model": (current or last or {}).get("model") or fallback_model,
        "transcript_path": transcript_path,
        "cwd": cwd,
        "project_name": project_name,
    }


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60}m"


def _short_path(path: str, home: str | None = None) -> str:
    if not path:
        return ""
    home = home or str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        path = "~" + path[len(home):]
    if len(path) > 42:
        parts = Path(path).parts
        if len(parts) >= 2:
            path = "…" + os.sep + os.path.join(*parts[-2:])
    return path


def _selected_items(state: dict[str, Any]) -> list[str]:
    config = state.get("config") if isinstance(state.get("config"), dict) else {}
    items = config.get("statusline_items")
    if isinstance(items, list) and items:
        return [str(item) for item in items]
    return ["model-with-reasoning", "current-dir", "thread-name"]


def _rate_limit_percent(state: dict[str, Any], long_window: bool) -> float | None:
    account = state.get("account") if isinstance(state.get("account"), dict) else {}
    snapshots = account.get("rate_limits")
    if not isinstance(snapshots, list):
        return None
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        for field in ("primary_limit", "secondary_limit"):
            window = snapshot.get(field)
            if not isinstance(window, dict):
                continue
            minutes = window.get("window_minutes")
            if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
                continue
            is_long = minutes > 24 * 60
            if is_long != long_window:
                continue
            used = window.get("used_percent")
            if isinstance(used, (int, float)) and not isinstance(used, bool):
                return float(used)
    return None


def _builtin_item_text(item: str, state: dict[str, Any]) -> tuple[str, str] | None:
    thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
    model = thread.get("model") if isinstance(thread.get("model"), dict) else {}
    workspace = thread.get("workspace") if isinstance(thread.get("workspace"), dict) else {}
    usage = thread.get("usage") if isinstance(thread.get("usage"), dict) else {}
    context = usage.get("context") if isinstance(usage.get("context"), dict) else {}
    app = state.get("app") if isinstance(state.get("app"), dict) else {}
    if item in ("run-state", "used-tokens", "total-input-tokens", "total-output-tokens"):
        return None
    if item == "model":
        name = str(model.get("display_name") or model.get("id") or "")
        return (name, "status-model") if name else None
    if item == "model-with-reasoning":
        name = str(model.get("display_name") or model.get("id") or "")
        reasoning = str(model.get("reasoning_level") or "")
        if name and reasoning:
            return f"{name} ({reasoning})", "status-model"
        return (name, "status-model") if name else None
    if item == "reasoning":
        reasoning = str(model.get("reasoning_level") or "")
        return (f"reasoning {reasoning}", "status-model") if reasoning else None
    if item == "provider":
        provider = str(model.get("provider") or "")
        return (provider, "status-model") if provider else None
    if item == "current-dir":
        cwd = _short_path(str(workspace.get("cwd") or ""))
        return (cwd, "status-path") if cwd else None
    if item == "project-name":
        cwd = str(workspace.get("cwd") or "")
        return (Path(cwd).name, "status-path") if cwd else None
    if item in ("thread-name", "thread-title"):
        name = str(thread.get("name") or "")
        return (name, "status-thread") if name else None
    if item == "thread-id":
        identifier = str(thread.get("id") or "")
        return (identifier[:8], "status-thread") if identifier else None
    if item == "codex-version":
        version = str(app.get("cli_version") or "")
        return (f"codex {version}", "status-metadata") if version else None
    if item == "approval-mode":
        approval = thread.get("approval") if isinstance(thread.get("approval"), dict) else {}
        policy = str(approval.get("policy") or "")
        return (policy, "status-mode") if policy else None
    if item == "permissions":
        permissions = thread.get("permissions") if isinstance(thread.get("permissions"), dict) else {}
        name = str(permissions.get("display_name") or "")
        return (name, "status-mode") if name else None
    if item in ("context-used", "context-remaining"):
        used = context.get("used_tokens")
        window = context.get("context_window_size")
        percentage = context.get("used_percentage")
        if not isinstance(percentage, (int, float)) and isinstance(used, (int, float)) and isinstance(window, (int, float)) and window:
            percentage = 100.0 * used / window
        if not isinstance(percentage, (int, float)) or isinstance(percentage, bool):
            return None
        if item == "context-used":
            return f"ctx {percentage:.0f}%", "status-usage"
        return f"ctx {max(0.0, 100.0 - float(percentage)):.0f}% left", "status-usage"
    if item == "context-window-size":
        window = context.get("context_window_size")
        if isinstance(window, (int, float)) and not isinstance(window, bool):
            return f"window {_format_tokens(int(window))}", "status-metadata"
        return None
    if item in ("five-hour-limit", "weekly-limit"):
        percentage = _rate_limit_percent(state, item == "weekly-limit")
        if percentage is None:
            return None
        label = "5h" if item == "five-hour-limit" else "7d"
        return f"{label} {percentage:.0f}%", "status-limit"
    return None


def _target_metrics(info: dict[str, Any]) -> dict[str, Any] | None:
    return info.get("current") if info.get("active") else info.get("last")


def render_statusline_ui(state: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    state = state if isinstance(state, dict) else {}
    children: list[dict[str, Any]] = []
    for item in _selected_items(state):
        rendered = _builtin_item_text(item, state)
        if rendered is None:
            continue
        text_value, color = rendered
        children.append(
            {
                "type": "text",
                "props": {"color": color},
                "children": [text_value],
            }
        )
    if info.get("active"):
        state_label = str(info.get("state") or "working")
        label = f"{state_label} {_format_duration(float(info.get('elapsed') or 0))}"
        badge_color = "warning" if state_label == "waiting" else "info"
        children.append(
            {
                "type": "badge",
                "props": {"color": badge_color},
                "children": [label],
            }
        )
    else:
        children.append(
            {
                "type": "badge",
                "props": {"color": "secondary"},
                "children": ["idle"],
            }
        )
    target = _target_metrics(info)
    currency = str((info.get("session") or {}).get("currency") or "USD")
    if target is not None:
        usage = target.get("usage") or zero_usage()
        label = "Prompt" if info.get("active") else "Last"
        children.append(
            {
                "type": "text",
                "props": {"color": "status-usage"},
                "children": [
                    f"{label} {_format_tokens(usage['total_tokens'])} tok / "
                    f"{_format_cost(target.get('cost'), currency)}"
                ],
            }
        )
        agents = int(target.get("subagent_count") or 0)
        live_agents = int(target.get("live_subagent_count") or 0)
        agent_text = f"{agents} agents"
        if live_agents:
            agent_text += f" ({live_agents} live)"
        children.append(
            {
                "type": "text",
                "props": {"color": "status-metadata"},
                "children": [
                    f"{int(target.get('llm_call_count') or 0)} calls · {agent_text}"
                ],
            }
        )
    session = info.get("session") or {}
    session_usage = session.get("usage") or zero_usage()
    children.append(
        {
            "type": "text",
            "props": {"color": "status-metadata"},
            "children": [
                f"Session {_format_tokens(session_usage['total_tokens'])} tok / "
                f"{_format_cost(session.get('cost'), currency)}"
            ],
        }
    )
    return {
        "type": "row",
        "props": {"gap": 2, "rowGap": 0, "wrap": "wrap"},
        "children": children,
    }


def format_progress_notification(info: dict[str, Any]) -> str:
    target = _target_metrics(info)
    session = info.get("session") or {}
    usage = (session.get("usage") or zero_usage())
    currency = str(session.get("currency") or "USD")
    if target is None:
        return f"Session {_format_tokens(usage['total_tokens'])} tok / {_format_cost(session.get('cost'), currency)}"
    target_usage = target.get("usage") or zero_usage()
    agents = int(target.get("subagent_count") or 0)
    live_agents = int(target.get("live_subagent_count") or 0)
    agent_text = f"{agents} agents"
    if live_agents:
        agent_text += f" ({live_agents} live)"
    label = "Prompt" if info.get("active") else "Last prompt"
    return (
        f"{label} {_format_tokens(target_usage['total_tokens'])} tok / "
        f"{_format_cost(target.get('cost'), currency)} · "
        f"{int(target.get('llm_call_count') or 0)} calls · {agent_text}"
    )


def format_progress_subtitle(info: dict[str, Any]) -> str | None:
    if not info.get("active"):
        return None
    session = info.get("session") or {}
    usage = session.get("usage") or zero_usage()
    currency = str(session.get("currency") or "USD")
    label = str(info.get("state") or "working").title()
    return (
        f"{label} · Session {_format_tokens(usage['total_tokens'])} tok / "
        f"{_format_cost(session.get('cost'), currency)}"
    )


def _state_target_payload(target: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(target, dict):
        return None
    usage = target.get("usage") or zero_usage()
    cost = target.get("cost")
    return {
        "tokens": int(usage.get("total_tokens", 0)),
        "input_tokens": int(usage.get("input_tokens", 0)),
        "cached_input_tokens": int(usage.get("cached_input_tokens", 0)),
        "cache_write_input_tokens": int(usage.get("cache_write_input_tokens", 0)),
        "output_tokens": int(usage.get("output_tokens", 0)),
        "cost": float(cost) if isinstance(cost, (int, float)) else None,
        "currency": str(target.get("currency") or "USD"),
        "calls": int(target.get("llm_call_count") or 0),
        "agents": int(target.get("subagent_count") or 0),
        "live_agents": int(target.get("live_subagent_count") or 0),
    }


def live_state_payload(
    info: dict[str, Any],
    session_id: str,
    turn_id: str,
    now: float,
    *,
    session_name: str | None = None,
) -> dict[str, Any]:
    target = info.get("current") if info.get("active") else info.get("last")
    session = info.get("session") or {}
    session_usage = session.get("usage") or zero_usage()
    session_cost = session.get("cost")
    elapsed = float(info.get("elapsed") or 0)
    return {
        "session_id": session_id,
        "session_name": (
            session_name
            if session_name is not None
            else session_name_for(session_id, transcript_path=info.get("transcript_path"))
        ),
        "turn_id": turn_id,
        "project_name": str(info.get("project_name") or ""),
        "cwd": str(info.get("cwd") or ""),
        "active": bool(info.get("active")),
        "state": str(info.get("state") or ("working" if info.get("active") else "idle")),
        "updated_at": now,
        "started_at": max(0.0, now - elapsed) if info.get("active") else now,
        "elapsed": elapsed,
        "model": str(info.get("model") or ""),
        "prompt": _state_target_payload(target),
        "session": {
            "tokens": int(session_usage.get("total_tokens", 0)),
            "cost": float(session_cost) if isinstance(session_cost, (int, float)) else None,
            "currency": str(session.get("currency") or "USD"),
        },
    }


def write_live_state(data_dir: str | Path, payload: dict[str, Any]) -> None:
    session_id = str(payload.get("session_id") or "unknown")
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id) or "unknown"
    directory = Path(data_dir) / "live"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{safe_id}.json"
        fd, temp_name = tempfile.mkstemp(prefix=f".{safe_id}.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.write("\n")
            os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
    except OSError:
        pass


def _live_state_path(data_dir: str | Path, session_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id) or "unknown") or "unknown"
    return Path(data_dir) / "live" / f"{safe_id}.json"


def clear_live_state(
    data_dir: str | Path, session_id: str, turn_id: str | None = None
) -> None:
    target = _live_state_path(data_dir, session_id)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if turn_id and str(payload.get("turn_id") or "") != str(turn_id):
        return
    try:
        target.unlink()
    except OSError:
        pass


def transcript_turn_finished(path: str | Path | None, turn_id: str = "") -> bool:
    if not path:
        return False
    try:
        file_path = Path(path)
        size = file_path.stat().st_size
        with file_path.open("rb") as handle:
            handle.seek(max(0, size - 256 * 1024))
            tail = handle.read()
    except OSError:
        return False
    for raw_line in tail.splitlines():
        if b"turn_aborted" not in raw_line and b"task_complete" not in raw_line:
            continue
        try:
            event = json.loads(raw_line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        event_type = str(payload.get("type") or "")
        if event_type not in ("turn_aborted", "task_complete", "task_completed"):
            continue
        event_turn = str(payload.get("turn_id") or payload.get("root_turn_id") or "")
        if not turn_id or event_turn == str(turn_id):
            return True
    return False
