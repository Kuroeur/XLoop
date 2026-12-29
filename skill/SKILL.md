---
name: xloop
description: Keep an agent session working unattended across multiple AI CLIs using live quota routing and scheduled wake-ups. Use when the user says xloop, wants the agent to keep working without stopping, or wants to rotate work across CLIs until quota resets.
---

# xloop

Use `~/.xloop/bin/xloop` to keep a session working continuously across CLIs without exhausting the orchestrator.

## Start and Stop

- Start with `~/.xloop/bin/xloop on "<goal>"` when the user asks to enable the loop.
- Turn it off with `~/.xloop/bin/xloop off` when the user asks, and never on your own initiative.
- Settings such as the priority list are in `config` in `~/.xloop/state.json`; change them only when the user asks.
- When the goal looks finished, look for the next useful experiment, check, or verification within the goal; do not invent work outside it.
- After compaction or whenever unsure about loop state, run `~/.xloop/bin/xloop status`.

## Work Cycle

1. Run `~/.xloop/bin/xloop status` before every hand-out (use `--refresh` right after a wake-up).
2. Pick one small, self-contained task that moves the goal forward.
3. Hand the task to the `recommend` target.
4. Verify the result yourself (tests, diffs, command output).
5. Note progress (in the mounted `xsession` if one is active) and repeat.

## Handing Out Work

- If `recommend` is `self`: use the CLI's built-in subagent or do the step directly.
- If `recommend` is another CLI (`<cli>:<model>`): split it at the first colon for `--to` and `--model`, and call
  `~/.xsession/bin/xsession --json subagent --to <cli> --model <id> [--effort E] [--write] --cwd DIR --task "..."`
- In Claude Code, start a worker that may take more than a few minutes as a background command: its completion wakes the session, so there is no need to poll it.
- While another CLI is recommended, `self` only plans, delegates, and reviews.
- Respect `max_parallel`: give parallel `--write` workers separate files or git worktrees; run heavy GPU or memory jobs one at a time.

## Effort Selection

Pick effort per task:
- `low`: searches, lookups, and summaries.
- `medium`: normal work (default).
- `high`: hard code changes or tricky debugging.
- `xhigh`: only after a failure at `high`.
- **Codex**: pass `--effort <level>`.
- **Antigravity**: append the level to the model id (e.g. `gemini-4-neon` -> `gemini-4-neon-medium`) and omit `--effort`.

## Errors and Cooldowns

- When a worker fails, record it with `~/.xloop/bin/xloop cooldown <cli[:model]|self> --kind <kind> [--reset-at ISO] [--reason "..."]` and move to the next entry:
  - Quota or rate limit -> `quota_5h` or `quota_weekly`
  - Login or auth failure -> `auth`
  - Timeout or network failure -> `transient`
- After a failed `--write` task, check `git status` and `git diff --stat` before retrying.
- After 2 failures on one CLI or 3 overall on the same direction, change direction.

## Standby and Wake-ups

- On `mode: standby`, save progress, schedule **one** wake-up at the printed time, and end the turn. Never poll quota.
  - **Claude Code**: one-shot `CronCreate` with the printed 5-field local cron.
  - **Antigravity**: one-shot `schedule` with `CronExpression`, `MaxIterations: 1`, `ExactTiming: true`.
  - **Codex**: use the sleep tool inside the turn (an idle Codex session cannot wake itself).
- Also set a backup wake-up when the only running thing is a process that never ends (such as a dev server).

## Paused and Safety

- On `mode: paused`, tell the user why and stop.
- The loop grants no extra permission. Skip and note anything destructive, public, paid, or needing user approval, and go on with other safe work.
