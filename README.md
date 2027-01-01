# xloop

`xloop` keeps an AI coding session working unattended until you turn it off. The main agent works as normal until its own quota drops to a threshold; after that, `xloop` picks the first free helper from a priority list. It uses live quotas from `xsession`, applies hysteresis and error cooldowns, and tells the agent when to sleep and wake.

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

- `xloop on "<goal>" [--main CLI] [--session-id ID]` — enable the loop for this session, refresh quota, and print status. Re-running without a goal keeps the current goal and any session config overrides.
- `xloop pause [--main CLI] [--session-id ID]` — stop the loop until `xloop resume`, keeping the goal and session settings. Does not query quota.
- `xloop resume [--main CLI] [--session-id ID]` — end a pause: refresh quota, decide again, and print status. It pauses again if the problem is still there. `xloop on` ends a pause too.
- `xloop off [--main CLI] [--session-id ID] [--all]` — disable the loop for this session (or all sessions), removing its temporary config overrides and session latches. Works even if `xsession` is missing.
- `xloop status [--refresh] [--json] [--main CLI] [--session-id ID]` — compute and print the current routing decision (`active`, `offload`, `standby`, or `paused`), compact `quota:` line (marking rollout fallbacks `stale`), `blocked`, and the active `rule:`; refreshes quota when the cache exceeds TTL or `--refresh` is set. From a plain terminal without `--main`, lists active sessions from `state.json` (or prints the `sessions` object with `--json`) without querying quota.
- `xloop config [--global] [--set KEY=JSON ...] [--unset KEY ...] [--json] [--main CLI] [--session-id ID]` — inspect or update global defaults or per-session overrides for any config key (validated and applied under lock, immediately recomputing cached mode/recommendation).
- `xloop cooldown <helper|main> --kind KIND [--reset-at ISO] [--reason TEXT]` — record an error cooldown (`quota_5h`, `quota_weekly`, `transient`, or `auth`) and print status without querying quota. `main` is the main agent; a `transient` failure of a helper that shares its quota blocks only that helper.
- `xloop clear <helper|main|all>` — remove cooldowns, lookup failures, and hysteresis latches for a target (a bare `cli` also clears its group cooldowns).

## Modes

The main agent is the session that runs the loop. Its own quota decides whether work is handed out; the priority list only decides to whom.

- `active`: the main agent is above its `main_offload_*` thresholds — it works as normal, with built-in subagents if needed, even if helpers are free.
- `offload`: the main agent is at or below a `main_offload_*` threshold and `recommend` is the first free helper — plan and brainstorm, write briefs/notes, read diff/report, run one read-only check per result, and commit; do not write/fix code, rebuild data, run experiments, search widely, start any built-in subagent except the recommended one, or poll; send fixes to a worker and end the turn once worker(s) are running.
- `standby`: the main agent hit a `main_standby_*` limit, or it must hand out work and no helper is free, and the wait is within `max_wait_hours` — set one wake-up first, hand any work (brainstorming and reviews too) to the `recommend` worker if there is one, do none of it yourself, and end the turn.
- `paused`: the user ran `xloop pause`, the wait exceeds `max_wait_hours`, or the main agent's login failed (`auth`) — tell the user why and stop. It never ends by itself, even when quota is back: only `xloop resume` (or `xloop on`) continues the loop. After a login failure, run `xloop clear main` first.

## Settings

Edit global defaults with `xloop config --global --set KEY=JSON` or override any key for just the current session with `xloop config --set KEY=JSON` (stored under `sessions.<id>.config` in `~/.xloop/state.json`, with per-session latch isolation; removed on `xloop off`):

| Key | Default | Description |
| --- | --- | --- |
| `priority` | `["codex:gpt-6.3-astra", "antigravity:gemini-4-neon"]` | Helpers in order: `cli`, `cli:model` or `cli:model:built-in`. |
| `model_config` | `{}` | Own limits for single helpers (see below). |
| `main_offload_5h_pct` | `15` | 5h threshold below/at which the main agent hands out work. |
| `main_offload_weekly_pct` | `10` | Weekly threshold below/at which the main agent hands out work. Higher saves more of its quota; `100` always hands out. |
| `main_standby_5h_pct` | `5` | 5h threshold below/at which the main agent enters standby (wakes when it recovers; free helpers can still be given work). |
| `main_standby_weekly_pct` | `5` | Weekly threshold below/at which the main agent enters standby. |
| `worker_min_5h_pct` | `15` | A helper is skipped at or below this 5h quota. |
| `worker_min_weekly_pct` | `5` | A helper is skipped at or below this weekly quota. |
| `max_wait_hours` | `12` | Waits longer than this enter `paused` mode instead of `standby`. |
| `backoff_min` | `[5, 15, 30]` | Backoff schedule (minutes) for unknown lookups and fallback cooldowns. |
| `quota_cache_ttl_sec` | `300` | Seconds before `status` refreshes cached quota. |
| `max_parallel_write` | `2` | Max parallel write workers (`1` when recommended 5h <= 25%). |
| `max_parallel_readonly` | `3` | Max parallel read-only workers (`1` when recommended 5h <= 25%). |

### Helpers

- `cli:model` starts through `xsession`, with exactly that model.
- `cli:model:built-in` starts the CLI's own subagent. It is skipped when another CLI runs the loop. In Claude Code the model must be `sonnet`, `opus`, `haiku` or `fable`; Claude Code picks the version.

`model_config` gives single helpers their own `worker_min_5h_pct` or `worker_min_weekly_pct`. Write the name as in `priority`:

```json
{
  "priority": ["codex:gpt-6.3-astra", "antigravity:gemini-4-neon", "claude-code:sonnet:built-in"],
  "model_config": {
    "claude-code:sonnet:built-in": {"worker_min_weekly_pct": 20}
  }
}
```

A built-in subagent uses the main agent's own quota. Here it stops at 20% weekly, so the main agent keeps enough to plan and review. It is only used if `main_offload_weekly_pct` is higher than its own limit.

### Upgrading

`self` is gone. Remove it from `priority` and rename the `self_*` settings to `main_*` in `state.json`; `--self` is now `--main`. `xloop` stops with a message until this is done.

## Limits

- Only Claude Code has a hook that enforces not stopping; other CLIs rely on skill instructions.
- The host CLI session must remain open and the computer must stay awake for scheduled wake-ups to run.
