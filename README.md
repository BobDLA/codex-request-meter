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

## Live status line

Codex CLI 0.171+ supports custom footer providers through the native MCP status
line protocol. The meter can run one so the current prompt's tokens, estimated cost,
model-call count, live subagent count, and session total update while the agent
is still working:

```text
GPT-6.3 Astra (high)  ~/work/project  [working 1m08s]  Prompt 1,354,232 tok / USD 0.0123  21 calls · 2 agents (1 live)  Session 5,005,526 tok / USD 0.1042
```

Install the status line provider together with the hooks:

```bash
uv tool install .
codex-request-meter-install --statusline
```

The installer adds `[mcp_servers.codex-request-meter]`, enables
`tui_extensions_statusline`, and sets
`tui.status_line_provider = { server = "codex-request-meter", tool = "statusline" }`
in `$CODEX_HOME/config.toml` without removing existing settings or comments.
Restart Codex, then choose **Codex Request Meter** in `/statusline` if it is not
already selected. Select **Default** there to switch back to the built-in
footer.

The provider follows the active rollout transcript incrementally and reuses the
meter's existing ledger for prompt boundaries, subagents, and pricing. If a
JSONL line does not have a `token_usage_record` yet, it uses the latest
`token_count` cumulative update, so the footer works even when
`PostModelRequest` is not installed. The provider runs once per Codex process
and is polled about once per second.

### Floating HUD for the desktop app (macOS)

Because the Codex desktop app has no custom footer surface, the meter can also
show a native always-on-top floating window on macOS:

```bash
codex-request-meter-install --statusline --desktop-notification --hud
codex-request-meter-hud
```

The window is a light rounded card that groups **all active sessions** by
project name (from hook `cwd` or rollout `session_meta.cwd`; up to five rows
plus an overflow count). Each project header shows its active session count,
and each session shows its name from `$CODEX_HOME/session_index.jsonl`
(falling back to the first user request in the rollout transcript; never a raw
id), elapsed time, and richer lines:

```text
Prompt 339,360 tok / USD 0.0265  [in 337,367 | cache 0 | out 1,993 | agents 1 | calls 4]
Session 27,361,995 tok / USD 0.1803
```

Inactive sessions are omitted; when none are active the card shows an idle
state. The card is draggable and remembers its position; **width is adjustable**
by dragging either vertical edge or the bottom-right grip (minimum 320 pt,
default 420 pt), and is remembered.
The header has a settings gear to choose visible fields, a pin toggle for
always-on-top, and a `×` close button. Field choices live in
`$XDG_CONFIG_HOME/codex-request-meter/hud.json` (or
`~/.config/codex-request-meter/hud.json`) and hot-reload on edit:

```json
{
  "fields": ["project", "session_name", "model", "prompt", "input", "cache", "output", "agents", "calls", "session", "elapsed"]
}
```

Remove entries such as `cache` or `agents` to hide them. `model` controls the
model line (short model name shown, full provider id on hover), `prompt`
controls the `Prompt tok / cost` prefix, `input`/`cache`/`output`/`agents`/`calls`
control the bracketed breakdown, `session` controls the session total line,
`elapsed` controls the running timer, and `project`/`session_name` control
grouping and names. Cost figures (`USD ...`) are bold. An unnamed session shows
`未命名会话`, never a raw id.
Clicking a session row opens that thread in the Codex desktop app via its
`codex://threads/<session_id>` deep link; the pointer changes to a hand over
rows. Background monitors also watch rollout transcripts for `task_complete`
and `turn_aborted`, so an interrupted or closed turn no longer stays stuck as
`working` with zero usage.
The `--hud` install flag builds the AppKit
companion once with `swiftc` into
`~/.local/share/codex-request-meter/CodexMeterHUD` (override with
`CODEX_METER_HUD_BIN`). Once built,
the existing trusted `UserPromptSubmit` hook launches it automatically when a
prompt starts, so closing the window with `×` does not require reinstalling;
the next prompt brings it back. No new hook event or trust approval is needed.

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

Desktop live progress uses the existing trusted `UserPromptSubmit` hook. When
`--desktop-notification` is enabled, that hook starts a detached background
monitor (`codex_request_meter.live_monitor`) for the turn. The monitor follows
the rollout ledger/transcript and updates one grouped macOS notification in
place (`terminal-notifier -group`) as model responses complete, so later calls
replace the earlier banner instead of stacking up. The final `Stop` summary
replaces the same notification group. On macOS without `terminal-notifier` it
falls back to `osascript`; without a group-capable notifier updates are
throttled. No new hook event or trust approval is required for this channel,
and the ChatGPT desktop app's GUI does not need to render a custom footer:
live progress is shown through Notification Center while the task runs.

`--live-notification` remains accepted as a compatibility alias for
`--desktop-notification`.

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
CC Switch-routed models carry a `ccs-<provider>/` prefix in Codex rollouts
(for example `ccs-krill-ai-v2/gpt-6.3-astra`); the meter also tries the model
ID without that prefix so it matches the bare `gpt-6.3-astra` price row.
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
- [OpenAI Codex custom status line guide](https://github.com/openai/codex/blob/main/codex-rs/skills/src/assets/samples/create-statusline/SKILL.md)
- Community status line providers such as [codex-hud](https://github.com/ifelseboyxx/codex-hud), [ccusage](https://github.com/ryoppippi/ccusage), and [xstatusline](https://www.npmjs.com/package/xstatusline) inspired the native footer integration. This project keeps its own prompt/subagent ledger and pricing rules so completed and live figures agree.

## License

MIT
