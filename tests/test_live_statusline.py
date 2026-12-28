import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from codex_request_meter.install import (  # noqa: E402
    ALL_METER_EVENTS,
    EVENTS,
    merge_codex_config,
    merge_hooks,
    statusline_command_args,
)
from codex_request_meter.live import (  # noqa: E402
    TranscriptTracker,
    build_live_info,
    clear_live_state,
    format_progress_notification,
    live_state_payload,
    project_name_for,
    render_statusline_ui,
    session_name_for,
    transcript_turn_finished,
    write_live_state,
)
from codex_request_meter.live_monitor import run_monitor  # noqa: E402
from codex_request_meter.hud import hud_binary_path  # noqa: E402
from codex_request_meter.meter import (  # noqa: E402
    Ledger,
    PriceTable,
    _handle_model_request,
    _handle_prompt_submit,
    _handle_stop,
    _handle_subagent_start,
    _handle_subagent_stop,
    _notify_desktop,
    _ensure_hud,
    _spawn_live_monitor,
    add_usage,
)
from codex_request_meter.statusline import StatuslineServer  # noqa: E402


def usage(input_tokens, cached, output):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "total_tokens": input_tokens + output,
    }


def token_count_event(value):
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": value}},
    }


def token_usage_event(value, turn_id, response_id, model="test-model"):
    return {
        "type": "token_usage_record",
        "payload": {
            "turn_id": turn_id,
            "response_id": response_id,
            "model": model,
            "usage": value,
            "thread_token_usage": value,
        },
    }


def append_events(path: Path, events, mode="a"):
    with path.open(mode, encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


class LiveStatuslineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.pricing_path = self.root / "pricing.json"
        self.pricing_path.write_text(
            json.dumps(
                {
                    "currency": "USD",
                    "models": {
                        "test-model": {
                            "input_per_million": 1,
                            "cached_input_per_million": 0.5,
                            "cache_write_input_per_million": 0,
                            "output_per_million": 2,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.pricing = PriceTable.load(
            self.pricing_path, cc_switch_db=self.root / "missing.db"
        )
        self.ledger = Ledger(self.data)
        self.root_transcript = self.root / "root.jsonl"
        self.child_transcript = self.root / "child.jsonl"

    def tearDown(self):
        self.temp.cleanup()

    def start_prompt(self, transcript=None, turn_id="turn-1", session_id="session"):
        transcript = transcript or self.root_transcript
        append_events(transcript, [token_count_event(usage(0, 0, 0))], mode="w" if not transcript.exists() else "a")
        _handle_prompt_submit(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session_id,
                "turn_id": turn_id,
                "model": "test-model",
                "transcript_path": str(transcript),
            },
            self.ledger,
        )
        return transcript

    def test_transcript_tracker_reads_incrementally_and_deduplicates_responses(self):
        tracker = TranscriptTracker()
        first = usage(100, 20, 10)
        append_events(
            self.root_transcript,
            [token_usage_event(first, "turn-1", "resp-a")],
            mode="w",
        )
        summary = tracker.turn_summary(self.root_transcript, "turn-1")
        self.assertEqual(summary["llm_call_count"], 1)
        self.assertEqual(summary["usage"]["total_tokens"], 110)

        second = usage(180, 60, 30)
        append_events(
            self.root_transcript,
            [
                token_usage_event(first, "turn-1", "resp-a"),
                token_usage_event(second, "turn-1", "resp-b"),
            ],
        )
        summary = tracker.turn_summary(self.root_transcript, "turn-1")
        self.assertEqual(summary["llm_call_count"], 2)
        expected = add_usage(first, second)
        self.assertEqual(summary["usage"], expected)

    def test_transcript_tracker_falls_back_to_token_count_for_old_rollouts(self):
        tracker = TranscriptTracker()
        append_events(
            self.root_transcript,
            [
                token_count_event(usage(0, 0, 0)),
                token_count_event(usage(40, 0, 5)),
                token_count_event(usage(90, 0, 12)),
            ],
            mode="w",
        )
        summary = tracker.turn_summary(
            self.root_transcript, "turn-old", baseline=usage(0, 0, 0)
        )
        self.assertEqual(summary["source"], "token_count")
        self.assertEqual(summary["llm_call_count"], 2)
        self.assertEqual(summary["usage"]["total_tokens"], 102)

    def test_live_turn_tracks_root_and_active_subagent_then_final_stop(self):
        self.start_prompt()
        root_first = usage(1_000, 200, 100)
        root_second = usage(2_000, 500, 200)
        append_events(
            self.root_transcript,
            [
                token_usage_event(root_first, "turn-1", "root-a"),
                token_usage_event(root_second, "turn-1", "root-b"),
                token_count_event(add_usage(root_first, root_second)),
            ],
        )

        append_events(self.child_transcript, [token_count_event(usage(0, 0, 0))], mode="w")
        _handle_subagent_start(
            {
                "hook_event_name": "SubagentStart",
                "session_id": "session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "child-1",
                "agent_type": "worker",
                "transcript_path": str(self.child_transcript),
            },
            self.ledger,
        )
        child_first = usage(300, 0, 40)
        append_events(
            self.child_transcript,
            [
                token_usage_event(child_first, "child-turn", "child-a"),
                token_count_event(child_first),
            ],
        )
        info = build_live_info(
            self.ledger.read(),
            "session",
            pricing=self.pricing,
            tracker=TranscriptTracker(),
        )
        self.assertTrue(info["active"])
        self.assertEqual(info["current"]["llm_call_count"], 3)
        self.assertEqual(info["current"]["subagent_count"], 1)
        self.assertEqual(info["current"]["live_subagent_count"], 1)
        expected_usage = add_usage(add_usage(root_first, root_second), child_first)
        self.assertEqual(info["current"]["usage"], expected_usage)
        expected_cost = sum(
            self.pricing.estimate("test-model", value)
            for value in (root_first, root_second, child_first)
        )
        self.assertAlmostEqual(info["current"]["cost"], expected_cost)

        child_second = usage(400, 100, 50)
        append_events(
            self.child_transcript,
            [
                token_usage_event(child_second, "child-turn", "child-b"),
                token_count_event(add_usage(child_first, child_second)),
            ],
        )
        _handle_subagent_stop(
            {
                "hook_event_name": "SubagentStop",
                "session_id": "session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "child-1",
                "agent_type": "worker",
                "transcript_path": str(self.root_transcript),
                "agent_transcript_path": str(self.child_transcript),
            },
            self.ledger,
            self.pricing,
        )
        info = build_live_info(
            self.ledger.read(),
            "session",
            pricing=self.pricing,
            tracker=TranscriptTracker(),
        )
        self.assertEqual(info["current"]["llm_call_count"], 4)
        self.assertEqual(info["current"]["subagent_count"], 1)
        self.assertEqual(info["current"]["live_subagent_count"], 0)
        self.assertEqual(
            info["current"]["usage"],
            add_usage(add_usage(root_first, root_second), add_usage(child_first, child_second)),
        )

        root_third = usage(500, 100, 60)
        root_total = add_usage(add_usage(root_first, root_second), root_third)
        append_events(
            self.root_transcript,
            [
                token_usage_event(root_third, "turn-1", "root-c"),
                token_count_event(root_total),
            ],
        )
        message = _handle_stop(
            {
                "hook_event_name": "Stop",
                "session_id": "session",
                "turn_id": "turn-1",
                "model": "test-model",
                "transcript_path": str(self.root_transcript),
            },
            self.ledger,
            self.pricing,
        )
        self.assertIn("agents 1", message)
        self.assertIn("calls 5", message)
        info = build_live_info(
            self.ledger.read(),
            "session",
            pricing=self.pricing,
            tracker=TranscriptTracker(),
        )
        self.assertFalse(info["active"])
        self.assertEqual(info["last"]["llm_call_count"], 5)
        self.assertEqual(info["last"]["subagent_count"], 1)
        self.assertEqual(info["session"]["usage"]["total_tokens"], 4650)
        hud_state = json.loads((self.data / "live" / "session.json").read_text())
        self.assertFalse(hud_state["active"])
        self.assertEqual(hud_state["prompt"]["calls"], 5)
        self.assertEqual(hud_state["session"]["tokens"], 4650)

    def test_model_call_records_and_live_desktop_notification(self):
        self.start_prompt()
        payload = {
            "hook_event_name": "PostModelRequest",
            "session_id": "session",
            "thread_id": "session",
            "turn_id": "turn-1",
            "model": "test-model",
            "status": "completed",
            "token_usage": usage(1_000, 200, 100),
            "response_id": "resp-root",
        }
        with mock.patch("codex_request_meter.meter._notify_desktop") as notify:
            _handle_model_request(payload, self.ledger, self.pricing, desktop_notification=True)
        self.assertEqual(notify.call_count, 1)
        message = notify.call_args.args[0]
        subtitle = notify.call_args.kwargs["subtitle"]
        self.assertIn("Prompt 1,100 tok", message)
        self.assertIn("1 calls", message)
        self.assertTrue(subtitle.startswith("Working"))
        self.assertEqual(notify.call_args.kwargs["group"], "codex-request-meter-session")
        _handle_model_request(payload, self.ledger, self.pricing)
        records = self.ledger.read()
        self.assertEqual(sum(record.get("kind") == "model_call" for record in records), 2)
        info = build_live_info(
            records,
            "session",
            pricing=self.pricing,
            prefer_recorded_calls=True,
        )
        self.assertEqual(info["current"]["llm_call_count"], 1)
        self.assertEqual(info["current"]["usage"]["total_tokens"], 1_100)

    def test_statusline_protocol_renders_live_tree_and_snapshot_fallback(self):
        self.start_prompt()
        append_events(
            self.root_transcript,
            [
                token_usage_event(usage(1_000, 200, 100), "turn-1", "root-a"),
                token_count_event(usage(1_000, 200, 100)),
            ],
        )
        state = {
            "app": {"cli_version": "0.180.0"},
            "config": {"statusline_items": ["model-with-reasoning", "current-dir", "thread-name", "context-used"]},
            "thread": {
                "id": "session",
                "name": "demo thread",
                "agent": {"state": "working"},
                "model": {"display_name": "Test Model", "reasoning_level": "high", "provider": "test"},
                "workspace": {"cwd": "/tmp/project"},
                "usage": {"context": {"context_window_size": 2000, "used_tokens": 500}},
            },
            "account": {
                "rate_limits": [
                    {
                        "limit_id": "codex",
                        "primary_limit": {"used_percent": 12, "window_minutes": 300},
                        "secondary_limit": {"used_percent": 34, "window_minutes": 10080},
                    }
                ]
            },
        }
        server = StatuslineServer(self.pricing_path, self.data)
        init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIn("result", init)
        tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        entrypoints = tools["result"]["tools"][0]["_meta"]["openai/ui"]["entrypoints"]
        self.assertEqual(entrypoints[0]["type"], "statusline")
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {
                    "uri": "ui://codex-request-meter/footer",
                    "_meta": {"com.openai/codex-statusline-state": state},
                },
            }
        )
        tree = json.loads(reply["result"]["contents"][0]["text"])
        rendered = json.dumps(tree, ensure_ascii=False)
        self.assertEqual(tree["type"], "row")
        self.assertIn("Test Model (high)", rendered)
        self.assertIn("/tmp/project", rendered)
        self.assertIn("working", rendered)
        self.assertIn("Prompt 1,100 tok", rendered)
        self.assertIn("1 calls", rendered)
        self.assertIn("ctx 25%", rendered)
        self.assertIn("Session 1,100 tok", rendered)
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        fallback_state = {
            "thread": {
                "id": "no-ledger-session",
                "agent": {"state": "ready"},
                "usage": {
                    "total": {
                        "total_input_tokens": 300,
                        "cache_read_input_tokens": 100,
                        "other_input_tokens": 200,
                        "output_tokens": 50,
                    },
                    "cost": {"total_cost_usd": 0.25},
                },
            }
        }
        info = build_live_info(
            [],
            "no-ledger-session",
            fallback_state,
            pricing=self.pricing,
            now=1_000,
        )
        fallback_tree = render_statusline_ui(fallback_state, info)
        self.assertIn("Session 350 tok / USD 0.2500", json.dumps(fallback_tree))
        self.assertIn("idle", json.dumps(fallback_tree))
        bad = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": "ui://other/footer"},
            }
        )
        self.assertEqual(bad["error"]["code"], -32602)

    def test_progress_notification_text_and_desktop_grouping(self):
        info = {
            "active": True,
            "state": "working",
            "elapsed": 12,
            "current": {
                "usage": usage(1_000, 200, 100),
                "cost": 0.001,
                "llm_call_count": 3,
                "subagent_count": 2,
                "live_subagent_count": 1,
                "model": "test-model",
            },
            "last": None,
            "session": {"usage": usage(2_000, 0, 200), "cost": 0.002, "currency": "USD"},
        }
        message = format_progress_notification(info)
        self.assertIn("Prompt 1,100 tok / USD 0.0010", message)
        self.assertIn("3 calls", message)
        self.assertIn("2 agents (1 live)", message)
        with (
            mock.patch("codex_request_meter.meter.sys.platform", "darwin"),
            mock.patch(
                "codex_request_meter.meter.shutil.which",
                return_value="/opt/homebrew/bin/terminal-notifier",
            ),
            mock.patch("codex_request_meter.meter.subprocess.run") as run,
        ):
            _notify_desktop(message, subtitle="Working · Session", group="codex-request-meter-s")
        command = run.call_args.args[0]
        self.assertIn("-subtitle", command)
        self.assertIn("-group", command)
        self.assertEqual(command[-1], "codex-request-meter-s")

    def test_prompt_hook_spawns_detached_live_monitor(self):
        with mock.patch("codex_request_meter.meter.subprocess.Popen") as popen:
            _spawn_live_monitor(
                {"session_id": "s1", "turn_id": "t1"},
                self.ledger,
                self.pricing_path,
            )
        self.assertEqual(popen.call_count, 1)
        command = popen.call_args.args[0]
        self.assertIn("codex_request_meter.live_monitor", command)
        self.assertIn("--session", command)
        self.assertIn("s1", command)
        self.assertIn("--turn", command)
        self.assertIn("t1", command)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_live_monitor_updates_notification_when_calls_change_and_stops(self):
        self.start_prompt()
        start_ts = float(self.ledger.read()[-1]["timestamp"])
        first = usage(1_000, 200, 100)
        second = usage(2_000, 500, 200)
        append_events(
            self.root_transcript,
            [
                token_usage_event(first, "turn-1", "root-a"),
                token_count_event(first),
            ],
        )
        clock = {"now": start_ts + 1.0, "calls": 0}
        notifications = []
        hud_states = []

        def now_fn():
            return clock["now"]

        def notify_fn(message, *, subtitle=None, group=None):
            notifications.append((message, subtitle, group))
            state_path = self.data / "live" / "session.json"
            if state_path.exists():
                hud_states.append(json.loads(state_path.read_text()))

        def sleep_fn(_seconds):
            clock["now"] += 2.0
            clock["calls"] += 1
            if clock["calls"] == 1:
                append_events(
                    self.root_transcript,
                    [
                        token_usage_event(second, "turn-1", "root-b"),
                        token_count_event(add_usage(first, second)),
                    ],
                )
            elif clock["calls"] == 2:
                self.ledger.append(
                    {
                        "kind": "prompt_complete",
                        "timestamp": clock["now"] + 0.1,
                        "session_id": "session",
                        "turn_id": "turn-1",
                        "model": "test-model",
                        "usage": add_usage(first, second),
                        "cost": 0.0055,
                        "currency": "USD",
                        "subagent_count": 0,
                        "llm_call_count": 2,
                    }
                )

        code = run_monitor(
            self.pricing_path,
            self.data,
            "session",
            "turn-1",
            interval=2.0,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
            notify_fn=notify_fn,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(notifications), 2)
        self.assertIn("1 calls", notifications[0][0])
        self.assertIn("2 calls", notifications[1][0])
        self.assertTrue(all(item[2] == "codex-request-meter-session" for item in notifications))
        self.assertTrue(all(item[1] and item[1].startswith("Working") for item in notifications))
        self.assertEqual(len(hud_states), 2)
        self.assertTrue(hud_states[-1]["active"])
        self.assertEqual(hud_states[-1]["prompt"]["calls"], 2)
        self.assertEqual(hud_states[-1]["prompt"]["tokens"], 3300)
        self.assertFalse((self.data / "live" / "session.json").exists())

    def test_ensure_hud_only_launches_when_binary_exists(self):
        fake_binary = self.root / "CodexMeterHUD"
        with mock.patch.dict(os.environ, {"CODEX_METER_HUD_BIN": str(fake_binary)}), mock.patch(
            "codex_request_meter.meter.subprocess.Popen"
        ) as popen:
            _ensure_hud(self.ledger)
            self.assertEqual(popen.call_count, 0)
            fake_binary.write_text("#!/bin/sh\n")
            self.assertEqual(hud_binary_path(), fake_binary)
            _ensure_hud(self.ledger)
        self.assertEqual(popen.call_count, 1)
        command = popen.call_args.args[0]
        self.assertEqual(command[0], str(fake_binary))
        self.assertEqual(command[1], "--state-dir")
        self.assertTrue(command[2].endswith("/live"))

    def test_session_names_are_loaded_into_live_state(self):
        codex_home = self.root / "codex-home"
        codex_home.mkdir()
        (codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": "session", "thread_name": "制作白熊骑自行车 SVG"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(session_name_for("session", codex_home), "制作白熊骑自行车 SVG")
        self.assertEqual(session_name_for("missing", codex_home), "")
        info = {
            "active": False,
            "state": "idle",
            "elapsed": 0,
            "model": "test-model",
            "current": None,
            "last": None,
            "session": {"usage": usage(12, 0, 3), "cost": 0.001, "currency": "USD"},
        }
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            payload = live_state_payload(info, "session", "turn-1", 100.0)
        self.assertEqual(payload["session_name"], "制作白熊骑自行车 SVG")
        self.assertEqual(payload["session"]["tokens"], 15)

    def test_session_name_falls_back_to_first_user_request_text(self):
        codex_home = self.root / "empty-codex-home"
        codex_home.mkdir()
        transcript = self.root / "title.jsonl"
        append_events(
            transcript,
            [
                {
                    "type": "session_meta",
                    "payload": {"id": "unknown-session", "cwd": "/Users/example/work/show_token"},
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>foo</INSTRUCTIONS>"}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "# Files mentioned by the user:\nfoo.png\n\n## My request:\n帮我检查一下这个实时状态窗口的显示问题",
                            }
                        ],
                    },
                },
            ],
            mode="w",
        )
        name = session_name_for("unknown-session", codex_home, transcript)
        self.assertEqual(name, "帮我检查一下这个实时状态窗口的显示问题")
        self.assertFalse(name.startswith("会话"))
        cwd, project_name = project_name_for(transcript)
        self.assertEqual(cwd, "/Users/example/work/show_token")
        self.assertEqual(project_name, "show_token")

    def test_aborted_turn_is_detected_and_stale_live_state_cleared(self):
        transcript = self.root / "aborted.jsonl"
        append_events(
            transcript,
            [
                {
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted", "turn_id": "turn-aborted"},
                }
            ],
            mode="w",
        )
        self.assertTrue(transcript_turn_finished(transcript, "turn-aborted"))
        self.assertFalse(transcript_turn_finished(transcript, "turn-other"))
        write_live_state(
            self.data,
            {"session_id": "session", "turn_id": "turn-aborted", "active": True},
        )
        state_path = self.data / "live" / "session.json"
        self.assertTrue(state_path.exists())
        clear_live_state(self.data, "session", "turn-other")
        self.assertTrue(state_path.exists())
        clear_live_state(self.data, "session", "turn-aborted")
        self.assertFalse(state_path.exists())

    def test_installer_merges_live_hook_and_statusline_config(self):
        hooks_path = self.root / "hooks.json"
        hooks_path.write_text(
            json.dumps({"hooks": {"PostModelRequest": [{"hooks": [{"type": "command", "command": "foreign"}]}]}}),
            encoding="utf-8",
        )
        command = "python -m codex_request_meter.meter --pricing /p.json --desktop-notification"
        merged = merge_hooks(hooks_path, command, events=ALL_METER_EVENTS)
        post_handlers = [
            handler
            for group in merged["hooks"]["PostModelRequest"]
            for handler in group["hooks"]
        ]
        self.assertTrue(any(handler.get("command") == "foreign" for handler in post_handlers))
        live = [handler for handler in post_handlers if handler.get("command") == command]
        self.assertEqual(len(live), 1)
        self.assertTrue(live[0].get("async"))
        hooks_path.write_text(json.dumps(merged), encoding="utf-8")
        merged_again = merge_hooks(hooks_path, command, events=ALL_METER_EVENTS)
        self.assertEqual(merged, merged_again)

        hooks_path.write_text(
            json.dumps({"hooks": {"PostModelRequest": [{"hooks": [{"type": "command", "command": "foreign"}]}]}}),
            encoding="utf-8",
        )
        disabled = merge_hooks(hooks_path, command, events=EVENTS)
        self.assertNotIn(
            command,
            [
                handler.get("command")
                for group in disabled["hooks"].get("PostModelRequest", [])
                for handler in group["hooks"]
            ],
        )
        self.assertIn(
            "foreign",
            [
                handler.get("command")
                for group in disabled["hooks"]["PostModelRequest"]
                for handler in group["hooks"]
            ],
        )

        existing = """# user comment
model = \"gpt-5.6\"

[tui]
screen_reader_detection_done = true

[features]
other_feature = false
"""
        args = ["/venv/python", "-m", "codex_request_meter.statusline", "--pricing", "/p.json"]
        updated = merge_codex_config(existing, args)
        self.assertIn("# user comment", updated)
        self.assertIn("screen_reader_detection_done = true", updated)
        self.assertIn("other_feature = false", updated)
        self.assertIn("[mcp_servers.codex-request-meter]", updated)
        self.assertIn('status_line_provider = { server = "codex-request-meter", tool = "statusline" }', updated)
        self.assertIn("tui_extensions_statusline = true", updated)
        self.assertEqual(merge_codex_config(updated, args), updated)
        try:
            import tomllib
        except ImportError:
            pass
        else:
            parsed = tomllib.loads(updated)
            self.assertEqual(
                parsed["tui"]["status_line_provider"],
                {"server": "codex-request-meter", "tool": "statusline"},
            )
            self.assertEqual(parsed["mcp_servers"]["codex-request-meter"]["command"], "/venv/python")
        with self.assertRaises(SystemExit):
            merge_codex_config("tui.status_line_provider = { server = \"x\", tool = \"y\" }\n", args)

    def test_statusline_command_args_build_module_invocation(self):
        args = statusline_command_args(Path("/tmp/pricing.json"))
        self.assertEqual(args[1:4], ["-m", "codex_request_meter.statusline", "--pricing"])
        self.assertEqual(args[4], "/tmp/pricing.json")


if __name__ == "__main__":
    unittest.main()
