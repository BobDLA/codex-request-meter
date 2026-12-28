import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from codex_request_meter.install import (  # noqa: E402
    bundled_pricing_path,
    ensure_pricing,
    hook_command as package_hook_command,
)
from codex_request_meter.meter import _notify_desktop
from scripts.codex_request_meter import (
    Ledger,
    PriceTable,
    _collect_children,
    _handle_prompt_submit,
    _handle_stop,
    _handle_subagent_start,
    _handle_subagent_stop,
    count_transcript_llm_calls,
    read_transcript_usage,
)
from scripts.install_codex_meter import EVENTS, merge_hooks


def usage(input_tokens, cached, output, total=None):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "total_tokens": total if total is not None else input_tokens + output,
    }


def write_transcript(path: Path, values):
    with path.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": value},
                        },
                    }
                )
                + "\n"
            )


def write_events(path: Path, events):
    with path.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


def token_count_record(value):
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": value}},
    }


def token_usage_record(value, turn_id, response_id):
    return {
        "type": "token_usage_record",
        "payload": {
            "turn_id": turn_id,
            "response_id": response_id,
            "usage": value,
            "thread_token_usage": value,
        },
    }


class MeterTests(unittest.TestCase):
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
        self.cc_switch_db = self.root / "cc-switch.db"
        self.pricing = PriceTable.load(self.pricing_path, cc_switch_db=self.cc_switch_db)
        self.transcript = self.root / "root.jsonl"
        write_transcript(self.transcript, [usage(100, 20, 10)])

    def tearDown(self):
        self.temp.cleanup()

    def test_reads_latest_cumulative_usage(self):
        write_transcript(self.transcript, [usage(100, 20, 10), usage(180, 60, 30)])
        expected = usage(180, 60, 30)
        expected["cache_write_input_tokens"] = 0
        self.assertEqual(read_transcript_usage(self.transcript), expected)

    def test_old_transcripts_count_distinct_cumulative_token_updates(self):
        values = [usage(40, 0, 5), usage(40, 0, 5), usage(90, 0, 12)]
        write_transcript(self.transcript, values)
        self.assertEqual(
            count_transcript_llm_calls(
                self.transcript,
                baseline=usage(0, 0, 0),
                final=values[-1],
            ),
            2,
        )

    def test_model_prices_match_supplied_rates(self):
        pricing = PriceTable.load(
            Path(__file__).parents[1] / "meter" / "pricing.json",
            cc_switch_db=self.cc_switch_db,
        )
        usage_value = {
            "input_tokens": 1_000_000,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "output_tokens": 1_000_000,
        }
        self.assertEqual(pricing.estimate("gpt-5.6-sol", usage_value), 35)
        self.assertEqual(pricing.estimate("gpt-5.6-terra", usage_value), 17.5)
        self.assertEqual(pricing.estimate("gpt-5.6-luna", usage_value), 7)

        astra_rates = pricing.rates_for("gpt-6-astra")
        self.assertEqual(
            astra_rates,
            {
                "input_per_million": 10,
                "cached_input_per_million": 1,
                "cache_write_input_per_million": 12.5,
                "output_per_million": 50,
            },
        )
        astra_usage = {
            "input_tokens": 1_000_000,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 250_000,
            "output_tokens": 1_000_000,
        }
        self.assertEqual(pricing.estimate("gpt-6-astra", astra_usage), 60.625)

    def test_cc_switch_reads_updates_and_preserves_user_overrides(self):
        with closing(sqlite3.connect(self.cc_switch_db)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE model_pricing (
                    model_id TEXT PRIMARY KEY,
                    input_cost_per_million TEXT,
                    output_cost_per_million TEXT,
                    cache_read_cost_per_million TEXT,
                    cache_creation_cost_per_million TEXT
                )
                """
            )
            connection.executemany(
                "INSERT INTO model_pricing VALUES (?, ?, ?, ?, ?)",
                [
                    ("test-model", "9", "9", "9", "9"),
                    ("gpt-6.3-astra", "8", "40", "0.4", "10"),
                    ("gpt-6.3-astra-high", "8", "40", "0.4", "10"),
                    ("gpt-6.2-sol", "2", "10", None, None),
                    ("accounts/fireworks/models/deepseek-v4p1-flash-1214", "9", "9", None, None),
                    ("deepseek-v4p1-flash-1214-flex", "0.075", "0.8", "0", "0"),
                ],
            )
            connection.commit()
            priced = usage(1_000_000, 200_000, 1_000_000)
            priced["cache_write_input_tokens"] = 300_000
            self.assertAlmostEqual(self.pricing.estimate("test-model", priced), 2.6)
            self.assertAlmostEqual(self.pricing.estimate("gpt-6.3-astra@high", priced), 47.08)
            self.assertEqual(
                self.pricing.estimate("gpt-6.2-sol", usage(1_000_000, 0, 1_000_000)),
                12,
            )
            self.assertIsNone(self.pricing.estimate("gpt-6.2-sol", priced))
            self.assertIsNone(self.pricing.estimate("gpt-6.3-astra-flex", priced))
            self.assertIsNone(self.pricing.estimate("gpt-6.3-astra-2026-12-01", priced))
            self.assertIsNone(PriceTable("EUR", {}, self.cc_switch_db).estimate("gpt-6.3-astra", priced))
            self.assertAlmostEqual(
                self.pricing.estimate("ccs-fireworks/accounts/fireworks/models/deepseek-v4p1-flash-1214", priced),
                0.7206,
            )
            self.assertAlmostEqual(
                self.pricing.estimate("ccs-fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex", priced),
                0.86,
            )
            overrides = PriceTable(
                "USD",
                {
                    model: {"input_per_million": 3, "output_per_million": output}
                    for model, output in (
                        ("gpt-6.3-astra", 11),
                        ("gpt-6.3-astra@xhigh", 17),
                        ("accounts/fireworks/models/*", 11),
                    )
                },
                self.cc_switch_db,
            )
            for model, expected in (
                ("gpt-6.3-astra@high", 14),
                ("gpt-6.3-astra-xhigh", 20),
                ("ccs-fireworks/accounts/fireworks/models/deepseek-v4p1-flash-1214", 14),
            ):
                with self.subTest(model=model):
                    self.assertEqual(overrides.estimate(model, usage(1_000_000, 0, 1_000_000)), expected)

            connection.execute(
                "UPDATE model_pricing SET output_cost_per_million = ? WHERE model_id = ?",
                ("50", "gpt-6.3-astra"),
            )
            connection.commit()
            fresh = PriceTable.load(self.pricing_path, cc_switch_db=self.cc_switch_db)
            self.assertAlmostEqual(fresh.estimate("gpt-6.3-astra", priced), 57.08)

    def test_cc_switch_provider_prefixed_models_resolve_bare_pricing(self):
        with closing(sqlite3.connect(self.cc_switch_db)) as connection:
            connection.execute(
                """
                CREATE TABLE model_pricing (
                    model_id TEXT PRIMARY KEY,
                    input_cost_per_million TEXT,
                    output_cost_per_million TEXT,
                    cache_read_cost_per_million TEXT,
                    cache_creation_cost_per_million TEXT
                )
                """
            )
            connection.executemany(
                "INSERT INTO model_pricing VALUES (?, ?, ?, ?, ?)",
                [
                    ("gpt-6.3-astra", "8", "40", "0.4", "10"),
                    ("gpt-6.2-sol", "2", "10", "0.1", "2.5"),
                ],
            )
            connection.commit()
        priced = usage(1_000_000, 200_000, 1_000_000)
        priced["cache_write_input_tokens"] = 300_000
        for model in (
            "ccs-krill-ai-v2/gpt-6.3-astra",
            "ccs-krill-ai-v2/gpt-6.3-astra@high",
            "ccs-krill-ai-v2/gpt-6.3-astra-high",
        ):
            with self.subTest(model=model):
                self.assertAlmostEqual(self.pricing.estimate(model, priced), 47.08)
        self.assertAlmostEqual(
            self.pricing.estimate("ccs-krill-ai-v2/gpt-6.2-sol", priced),
            11.77,
        )
        self.assertIsNone(self.pricing.estimate("ccs-krill-ai-v2/gpt-6.3-astra-flex", priced))
        self.assertIsNone(self.pricing.estimate("ccs-other-provider/gpt-6.3-astra-flex", priced))
        override = PriceTable(
            "USD",
            {"gpt-6.3-astra": {"input_per_million": 3, "output_per_million": 11}},
            self.cc_switch_db,
        )
        self.assertEqual(
            override.estimate("ccs-krill-ai-v2/gpt-6.3-astra", usage(1_000_000, 0, 1_000_000)),
            14,
        )
        exact = PriceTable(
            "USD",
            {"ccs-krill-ai-v2/gpt-6.3-astra": {"input_per_million": 1, "output_per_million": 2}},
            self.cc_switch_db,
        )
        self.assertEqual(
            exact.estimate("ccs-krill-ai-v2/gpt-6.3-astra", usage(1_000_000, 0, 1_000_000)),
            3,
        )

    def test_fireworks_prices_distinguish_standard_and_flex(self):
        self.cc_switch_db.write_text("not a database", encoding="utf-8")
        priced = usage(1_000_000, 200_000, 1_000_000)
        priced["cache_write_input_tokens"] = 300_000
        prefix = "ccs-fireworks/accounts/fireworks/"
        standard = prefix + "models/deepseek-v4p1-flash-1214"
        flex = prefix + "routers/deepseek-v4p1-flash-1214-flex"
        self.assertAlmostEqual(self.pricing.estimate(standard, priced), 0.7206)
        self.assertAlmostEqual(self.pricing.estimate(flex, priced), 0.66)
        self.assertIsNone(self.pricing.estimate(flex + "-spot", priced))
        self.assertIsNone(self.pricing.estimate(standard.replace("1214", "1017"), priced))
        self.assertIsNone(self.pricing.estimate(standard.replace("ccs-fireworks", "other"), priced))

    def test_package_bundles_pricing_and_generates_portable_hook(self):
        target = self.root / "config" / "pricing.json"
        self.assertFalse(target.exists())
        ensure_pricing(target)
        self.assertEqual(target.read_text(encoding="utf-8"), bundled_pricing_path().read_text(encoding="utf-8"))
        command = package_hook_command(target)
        self.assertIn("-m codex_request_meter.meter", command)
        self.assertIn(str(target), command)
        self.assertIn("--desktop-notification", package_hook_command(target, desktop_notification=True))

    def test_desktop_notification_uses_macos_notification_center(self):
        with (
            mock.patch("codex_request_meter.meter.sys.platform", "darwin"),
            mock.patch("codex_request_meter.meter.shutil.which", return_value=None),
            mock.patch("codex_request_meter.meter.subprocess.run") as run,
        ):
            _notify_desktop("Prompt 100 tok / USD 0.0010")

        command = run.call_args.args[0]
        self.assertEqual(command[0], "/usr/bin/osascript")
        self.assertIn("Prompt 100 tok / USD 0.0010", command[-1])

    def test_desktop_notification_prefers_terminal_notifier_when_available(self):
        with (
            mock.patch("codex_request_meter.meter.sys.platform", "darwin"),
            mock.patch(
                "codex_request_meter.meter.shutil.which",
                return_value="/opt/homebrew/bin/terminal-notifier",
            ),
            mock.patch("codex_request_meter.meter.subprocess.run") as run,
        ):
            _notify_desktop("Prompt 100 tok / USD 0.0010")

        self.assertEqual(
            run.call_args.args[0],
            [
                "/opt/homebrew/bin/terminal-notifier",
                "-title",
                "Codex Request Meter",
                "-message",
                "Prompt 100 tok / USD 0.0010",
            ],
        )

    def test_prompt_delta_and_session_summary(self):
        ledger = Ledger(self.data)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "turn_id": "turn-1",
            "model": "test-model",
            "transcript_path": str(self.transcript),
        }
        _handle_prompt_submit(payload, ledger)
        write_transcript(self.transcript, [usage(100, 20, 10), usage(180, 60, 30)])
        message = _handle_stop(
            {
                "hook_event_name": "Stop",
                "session_id": "session",
                "turn_id": "turn-1",
                "model": "test-model",
                "transcript_path": str(self.transcript),
            },
            ledger,
            self.pricing,
        )
        self.assertIn("Prompt 100 tok", message)
        self.assertIn("Session 100 tok", message)
        self.assertIn("USD", message)
        self.assertIn("calls 1", message)

    def test_prompt_summary_counts_unique_model_calls_across_subagents(self):
        ledger = Ledger(self.data)
        write_events(self.transcript, [token_count_record(usage(0, 0, 0))])
        root_payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "turn_id": "turn-calls",
            "model": "test-model",
            "transcript_path": str(self.transcript),
        }
        _handle_prompt_submit(root_payload, ledger)
        write_events(
            self.transcript,
            [
                token_usage_record(usage(10, 0, 1), "other-turn", "resp-other"),
                token_usage_record(usage(60, 0, 10), "turn-calls", "resp-a"),
                token_count_record(usage(60, 0, 10)),
                token_usage_record(usage(60, 0, 10), "turn-calls", "resp-a"),
                token_count_record(usage(60, 0, 10)),
                token_usage_record(usage(100, 0, 20), "turn-calls", "resp-b"),
                token_count_record(usage(100, 0, 20)),
            ],
        )

        child = self.root / "child-calls.jsonl"
        write_events(child, [token_count_record(usage(0, 0, 0))])
        _handle_subagent_start(
            {
                "hook_event_name": "SubagentStart",
                "session_id": "child-session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "a1",
                "agent_type": "worker",
                "transcript_path": str(child),
            },
            ledger,
        )
        write_events(
            child,
            [
                token_usage_record(usage(20, 0, 5), "child-turn", "resp-child-a"),
                token_count_record(usage(20, 0, 5)),
                token_usage_record(usage(40, 0, 10), "child-turn", "resp-child-b"),
                token_usage_record(usage(40, 0, 10), "child-turn", "resp-child-b"),
                token_count_record(usage(40, 0, 10)),
            ],
        )
        _handle_subagent_stop(
            {
                "hook_event_name": "SubagentStop",
                "session_id": "child-session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "a1",
                "agent_type": "worker",
                "transcript_path": str(self.transcript),
                "agent_transcript_path": str(child),
            },
            ledger,
            self.pricing,
        )
        message = _handle_stop(
            {
                "hook_event_name": "Stop",
                "session_id": "session",
                "turn_id": "turn-calls",
                "model": "test-model",
                "transcript_path": str(self.transcript),
            },
            ledger,
            self.pricing,
        )
        self.assertIn("agents 1", message)
        self.assertIn("calls 4", message)
        completed = [
            record
            for record in ledger.read()
            if record.get("kind") == "prompt_complete"
        ][-1]
        self.assertEqual(completed["llm_call_count"], 4)

    def test_subagent_is_included_once(self):
        ledger = Ledger(self.data)
        child = self.root / "child.jsonl"
        write_transcript(child, [usage(0, 0, 0), usage(50, 10, 5)])
        _handle_subagent_start(
            {
                "hook_event_name": "SubagentStart",
                "session_id": "child-session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "a1",
                "agent_type": "worker",
                "transcript_path": str(child),
            },
            ledger,
        )
        write_transcript(child, [usage(0, 0, 0), usage(50, 10, 5), usage(75, 20, 9)])
        _handle_subagent_stop(
            {
                "hook_event_name": "SubagentStop",
                "session_id": "child-session",
                "turn_id": "child-turn",
                "model": "test-model",
                "agent_id": "a1",
                "agent_type": "worker",
                "transcript_path": str(self.transcript),
                "agent_transcript_path": str(child),
            },
            ledger,
            self.pricing,
        )
        records = ledger.read()
        children, cost, count, llm_calls, known = _collect_children(
            records, str(self.transcript), 0, 9999999999, self.pricing, set()
        )
        self.assertEqual(children["total_tokens"], 29)
        self.assertEqual(count, 1)
        self.assertEqual(llm_calls, 1)
        self.assertTrue(known)
        self.assertIsNotNone(cost)

        completed = records[-1]
        completed["cost"] = 7
        _, cost, _, llm_calls, known = _collect_children(
            records, str(self.transcript), 0, 9999999999, self.pricing, set()
        )
        self.assertTrue(known)
        self.assertEqual(cost, 7)
        self.assertEqual(llm_calls, 1)
        completed.pop("currency")
        _, cost, _, llm_calls, known = _collect_children(
            records, str(self.transcript), 0, 9999999999, self.pricing, set()
        )
        self.assertFalse(known)
        self.assertIsNone(cost)
        self.assertEqual(llm_calls, 1)

        completed.pop("llm_call_count", None)
        _, _, _, llm_calls, _ = _collect_children(
            records, str(self.transcript), 0, 9999999999, self.pricing, set()
        )
        self.assertEqual(llm_calls, 1)

    def test_unknown_price_keeps_token_summary(self):
        ledger = Ledger(self.data)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "turn_id": "turn-unknown",
            "model": "unknown-model",
            "transcript_path": str(self.transcript),
        }
        _handle_prompt_submit(payload, ledger)
        write_transcript(self.transcript, [usage(100, 20, 10), usage(180, 60, 30)])
        message = _handle_stop(
            {
                "hook_event_name": "Stop",
                "session_id": "session",
                "turn_id": "turn-unknown",
                "model": "unknown-model",
                "transcript_path": str(self.transcript),
            },
            ledger,
            self.pricing,
        )
        self.assertIn("Prompt 100 tok", message)
        self.assertIn("USD n/a", message)

    def test_stop_summary_prices_cc_switch_prefixed_model(self):
        with closing(sqlite3.connect(self.cc_switch_db)) as connection:
            connection.execute(
                """
                CREATE TABLE model_pricing (
                    model_id TEXT PRIMARY KEY,
                    input_cost_per_million TEXT,
                    output_cost_per_million TEXT,
                    cache_read_cost_per_million TEXT,
                    cache_creation_cost_per_million TEXT
                )
                """
            )
            connection.execute(
                "INSERT INTO model_pricing VALUES (?, ?, ?, ?, ?)",
                ("gpt-6.3-astra", "8", "40", "0.4", "10"),
            )
            connection.commit()
        ledger = Ledger(self.data)
        write_transcript(self.transcript, [usage(0, 0, 0)])
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "turn_id": "turn-prefixed",
            "model": "ccs-krill-ai-v2/gpt-6.3-astra",
            "transcript_path": str(self.transcript),
        }
        _handle_prompt_submit(payload, ledger)
        write_transcript(self.transcript, [usage(1_000_000, 200_000, 1_000_000)])
        message = _handle_stop(payload, ledger, self.pricing)
        self.assertIn("USD 46.4800", message)
        self.assertNotIn("n/a", message)

    def test_session_estimates_older_unpriced_turn_without_subagents(self):
        ledger = Ledger(self.data)
        prior = {
            "kind": "prompt_complete",
            "session_id": "session",
            "turn_id": "old-turn",
            "model": "test-model",
            "usage": usage(1_000_000, 0, 1_000_000),
            "subagent_count": 0,
            "cost": None,
            "message": "Prompt 2,000,000 tok / EUR n/a",
        }
        ledger.append(prior)
        ledger.append({
            **prior,
            "turn_id": "charged-turn",
            "cost": 4,
            "message": "Prompt 2,000,000 tok / USD 4.0000",
        })
        payload = {
            "session_id": "session",
            "turn_id": "new-turn",
            "model": "test-model",
            "transcript_path": str(self.transcript),
        }
        _handle_prompt_submit(payload, ledger)
        write_transcript(self.transcript, [usage(1_000_100, 20, 1_000_010)])
        message = _handle_stop(payload, ledger, self.pricing)
        self.assertIn("Session 6,000,000 tok / USD 10.0000", message)
        self.assertEqual(ledger.read()[0], prior)

    def test_installer_preserves_existing_hooks_and_is_idempotent(self):
        hooks_path = self.root / "hooks.json"
        hooks_path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [
                            {
                                "hooks": [
                                    {"type": "command", "command": "existing-hook"}
                                ]
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        command = "meter-command"
        merged = merge_hooks(hooks_path, command)
        hooks_path.write_text(json.dumps(merged), encoding="utf-8")
        merged_again = merge_hooks(hooks_path, command)
        self.assertEqual(
            sum(
                handler.get("command") == "existing-hook"
                for group in merged_again["hooks"]["Stop"]
                for handler in group["hooks"]
            ),
            1,
        )
        for event in EVENTS:
            self.assertTrue(
                any(
                    handler.get("command") == command
                    for group in merged_again["hooks"][event]
                    for handler in group["hooks"]
                )
            )

    def test_installer_replaces_legacy_absolute_meter_hooks(self):
        hooks_path = self.root / "hooks.json"
        hooks_path.write_text(
            json.dumps(
                {
                    "hooks": {
                        event: [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "/old/python scripts/codex_request_meter.py --pricing /old/meter/pricing.json",
                                    }
                                ]
                            }
                        ]
                        for event in EVENTS
                    }
                }
            ),
            encoding="utf-8",
        )
        merged = merge_hooks(hooks_path, "python -m codex_request_meter.meter")
        for event in EVENTS:
            commands = [
                handler.get("command")
                for group in merged["hooks"][event]
                for handler in group.get("hooks", [])
            ]
            self.assertNotIn("/old/python scripts/codex_request_meter.py --pricing /old/meter/pricing.json", commands)

    def test_installer_replaces_existing_package_meter_hook_when_options_change(self):
        hooks_path = self.root / "hooks.json"
        old_command = "python -m codex_request_meter.meter --pricing /old/pricing.json"
        hooks_path.write_text(
            json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": old_command}]}] for event in EVENTS}}),
            encoding="utf-8",
        )
        merged = merge_hooks(hooks_path, "python -m codex_request_meter.meter --pricing /new/pricing.json --desktop-notification")
        for event in EVENTS:
            commands = [
                handler.get("command")
                for group in merged["hooks"][event]
                for handler in group.get("hooks", [])
            ]
            self.assertNotIn(old_command, commands)


if __name__ == "__main__":
    unittest.main()
