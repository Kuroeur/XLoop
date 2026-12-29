# xloop

`xloop` keeps an AI coding session working unattended until you turn it off. It routes each next task to the best available CLI from a priority list using live quotas from `xsession`, applies hysteresis and error cooldowns, and tells the agent when to sleep and wake.

## Requirements

- `xsession` (`~/.xsession/bin/xsession`, configurable via `$XSESSION_BIN`)
- Python 3.10+ (standard library only)
- Linux or macOS

## Install

1. Clone this repository to `~/.xloop`:

```bash
git clone <repo-url> ~/.xloop
```

2. Symlink the skill for your CLIs:

```bash
mkdir -p ~/.agents/skills ~/.claude/skills ~/.gemini/config/skills
ln -sfn ~/.xloop/skill ~/.agents/skills/xloop
ln -sfn ~/.xloop/skill ~/.claude/skills/xloop
ln -sfn ~/.xloop/skill ~/.gemini/config/skills/xloop
```

3. For Claude Code, add the `UserPromptSubmit` and `Stop` hooks to `~/.claude/settings.json` next to any existing hooks:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "~/.xloop/hooks/claude_code.py",
            "timeout": 10
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "~/.xloop/hooks/claude_code.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

## Commands

All commands read and write `$XLOOP_HOME/state.json` (default `~/.xloop/state.json`).

- `xloop on "<goal>" [--self CLI] [--session-id ID]` — enable the loop for this session, refresh quota, and print status. Re-running without a goal keeps the current goal and any session config overrides.
- `xloop off [--self CLI] [--session-id ID] [--all]` — disable the loop for this session (or all sessions), removing its temporary config overrides and session latches. Works even if `xsession` is missing.
- `xloop status [--refresh] [--json] [--self CLI] [--session-id ID]` — compute and print the current routing decision (`active`, `offload`, `standby`, or `paused`), compact `quota:` line (marking rollout fallbacks `stale`), `blocked`, and the active `rule:`; refreshes quota when the cache exceeds TTL or `--refresh` is set. From a plain terminal without `--self`, lists active sessions from `state.json` (or prints the `sessions` object with `--json`) without querying quota.
- `xloop config [--global] [--set KEY=JSON ...] [--unset KEY ...] [--json] [--self CLI] [--session-id ID]` — inspect or update global defaults or per-session overrides for any config key (validated and applied under lock, immediately recomputing cached mode/recommendation).
- `xloop cooldown <cli[:model]|self> --kind KIND [--reset-at ISO] [--reason TEXT]` — record an error cooldown (`quota_5h`, `quota_weekly`, `transient`, or `auth`) and print status without querying quota.
- `xloop clear <cli[:model]|self|all>` — remove cooldowns, lookup failures, and hysteresis latches for a target (a bare `cli` also clears its group cooldowns).

## Modes

- `active`: `recommend` is `self` — execute directly or with built-in subagents.
- `offload`: `recommend` is another CLI — plan and brainstorm, write briefs/notes, read diff/report, run one read-only check per result, and commit; do not write/fix code, rebuild data, run experiments, search widely, use built-in subagents, or poll; send fixes to a worker and end the turn once worker(s) are running.
- `standby`: `self` hit standby limits or all entries are blocked within `max_wait_hours` — set one wake-up first, hand any work (brainstorming and reviews too) to the `recommend` worker if there is one, do none of it yourself, and end the turn.
- `paused`: wait exceeds `max_wait_hours` or `auth` failed — tell the user why and stop (`xloop off` removes the session; `paused` keeps it saved).

## Settings

Edit global defaults with `xloop config --global --set KEY=JSON` or override any key for just the current session with `xloop config --set KEY=JSON` (stored under `sessions.<id>.config` in `~/.xloop/state.json`, with per-session latch isolation; removed on `xloop off`):

| Key | Default | Description |
| --- | --- | --- |
| `priority` | `["codex:gpt-6.3-astra", "antigravity:gemini-4-neon", "self"]` | Ordered routing candidates (`self`, `cli`, or `cli:model`). |
| `self_offload_5h_pct` | `15` | 5h threshold below/at which `self` stops executing tasks. |
| `self_offload_weekly_pct` | `10` | Weekly threshold below/at which `self` stops executing tasks. |
| `self_standby_5h_pct` | `5` | 5h threshold below/at which `self` enters standby (wakes when `self` recovers; free workers can still be given work). |
| `self_standby_weekly_pct` | `5` | Weekly threshold below/at which `self` enters standby. |
| `worker_min_5h_pct` | `15` | 5h minimum threshold for worker CLIs. |
| `worker_min_weekly_pct` | `5` | Weekly minimum threshold for worker CLIs. |
| `max_wait_hours` | `12` | Waits longer than this enter `paused` mode instead of `standby`. |
| `backoff_min` | `[5, 15, 30]` | Backoff schedule (minutes) for unknown lookups and fallback cooldowns. |
| `quota_cache_ttl_sec` | `300` | Seconds before `status` refreshes cached quota. |
| `max_parallel_write` | `2` | Max parallel write workers (`1` when recommended 5h <= 25%). |
| `max_parallel_readonly` | `3` | Max parallel read-only workers (`1` when recommended 5h <= 25%). |

## Limits

- Only Claude Code has a hook that enforces not stopping; other CLIs rely on skill instructions.
- The host CLI session must remain open and the computer must stay awake for scheduled wake-ups to run.
