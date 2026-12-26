# Codex Request Meter

This repository contains a Codex hook that reports usage and model-call count
for one user prompt, including thread-spawned subagents. The completed result
is rendered inside the Codex TUI as a hook log, for example:

```text
Prompt 12,345 tok / USD 0.0123  [in 10,000 | cache 8,000 | out 2,345 | agents 2 | calls 9]  Session 98,765 tok / USD 0.1042
```

`calls` is the number of model responses in the prompt turn, including model
calls made by subagents and nested subagents. Newer Codex rollouts identify
each response with `token_usage_record`; older rollouts fall back to distinct
cumulative `token_count` updates within the turn.

The session's built-in `used-tokens` status-line item remains available. The
meter's session figure additionally includes subagents. The compact summary
uses Codex's normal transcript styling; hook `systemMessage` does not expose a
stable color field, so the hook deliberately avoids raw ANSI escape sequences.

The ChatGPT desktop app can execute these hooks, but its current GUI does not
render hook `systemMessage` output as a transcript message. To show completed
summaries outside the conversation, install with the optional desktop
notification channel:

```bash
codex-request-meter-install --desktop-notification
```

On macOS, install `terminal-notifier` for the reliable notification backend:

```bash
brew install terminal-notifier
```

The hook falls back to `osascript` when it is unavailable. Start a new
ChatGPT/Codex thread after reinstalling and approve the hook again if the app
asks. The ledger remains the source of record at
`~/.codex/request-meter/events.jsonl`.

## Install

Recommended installation from this repository or a GitHub clone:

```bash
uv tool install .
codex-request-meter-install
```

For this private GitHub repository:

```bash
uv tool install git+https://github.com/BobDLA/codex-request-meter
codex-request-meter-install
```

`pipx install` can be used instead of `uv tool install`. The installer merges
hooks into `$CODEX_HOME/hooks.json` (or `~/.codex/hooks.json`), preserves
existing hooks, replaces this project's old absolute-path hook, and creates a
`.bak` copy when that file already exists. Start a new Codex session and
approve hook trust if Codex asks.

The default user pricing file is
`$XDG_CONFIG_HOME/codex-request-meter/pricing.json`, or
`~/.config/codex-request-meter/pricing.json` when `XDG_CONFIG_HOME` is unset.
The first install copies the bundled table there; later installs preserve local
edits. Override it explicitly with `codex-request-meter-install --pricing
/path/to/pricing.json`.

For local development, the legacy command remains available:

```bash
python3 scripts/install_codex_meter.py
```

## Configure prices

Prices are per one million tokens. The hook checks your pricing file first.
For missing models on a USD table it reads CC Switch's local
`~/.cc-switch/cc-switch.db` price table, then checks the bundled defaults.
Updates to the CC Switch table take effect on the next hook invocation.
CC Switch manages its own upstream price sync, which can be enabled under
Usage → Settings → Pricing. The meter can use its configured and bundled
prices when CC Switch is unavailable.

`meter/pricing.json` and `src/codex_request_meter/data/pricing.json` contain
the same defaults. They include the supplied GPT-5.6 and GPT-6 Astra rates and
distinct [Fireworks Standard and Flex rates](https://fireworks.ai/pricing) for
DeepSeek V4.1 Flash 1214.

| Model | Input | Cached input | Cache write | Output |
| --- | ---: | ---: | ---: | ---: |
| `gpt-5.6` / `gpt-5.6-sol` | $5.00 | $0.50 | $5.00 | $30.00 |
| `gpt-5.6-terra` | $2.50 | $0.25 | $2.50 | $15.00 |
| `gpt-5.6-luna` | $1.00 | $0.10 | $1.00 | $6.00 |
| `gpt-6-astra` | $10.00 | $1.00 | $12.50 | $50.00 |

The meter accepts separate cache-write rates because Codex transcripts can
expose that bucket. For models whose supplied price list has no separate
cache-write price, cache writes use the corresponding ordinary input rate. If a
provider has a different cache-write price, replace that field for the affected
model.

The meter distinguishes ordinary input, cached input, cache-write input, and
output tokens. Input and output rates are required for an estimate. Cache rates
are required when the corresponding token count is nonzero. Reasoning output
is included in the provider's output count. Estimates use the matched model's
base rates. Long-context surcharges and service tiers that share a model ID
may differ from the estimate.

When a required rate is unavailable, the hook still shows tokens and displays
`USD n/a` for the cost. The session total can estimate previously unpriced
turns when the ledger records zero subagents. This uses the current configured
rates and leaves the historical ledger entries as recorded.

## Verify

```bash
python3 -m unittest discover -s tests -v
python3 -m pip install -e .
codex-request-meter-install --dry-run
```

Usage events are stored in `~/.codex/request-meter/events.jsonl`.

The meter includes Codex `thread_spawn` subagents, including nested agents.
Internal system work such as guardian agents does not expose the lifecycle
hooks needed to attribute its tokens to a user prompt, so those costs remain
outside the prompt total.

## Acknowledgments

- [Linux DO](https://linux.do/) — Learn AI, go LinuxDO!

## License

MIT
