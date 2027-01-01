---
name: xloop
description: Keep an agent session working unattended across multiple AI CLIs using live quota routing and scheduled wake-ups. Use when the user says xloop, wants the agent to keep working without stopping, or wants to rotate work across CLIs until quota resets.
---

# xloop

Use `~/.xloop/bin/xloop` to keep a session working continuously across CLIs without exhausting the orchestrator.

## Start and Stop

- Start with `~/.xloop/bin/xloop on "<goal>"` when the user asks to enable the loop.
- When the user asks to pause the loop, run `~/.xloop/bin/xloop pause`. It keeps the goal and settings.
- Turn it off with `~/.xloop/bin/xloop off` when the user asks, and never on your own initiative.
- Global and per-session settings are managed with `~/.xloop/bin/xloop config` (`--set KEY=JSON`, `--unset KEY`, `--global`); change them only when the user asks. Session overrides are cleared automatically on `xloop off`.
- For "stop executing myself once weekly hits X%", set `main_offload_weekly_pct=X` (not `main_standby_weekly_pct`, which pauses the whole loop when reset is > 12h away).
- When the goal looks finished, look for the next useful experiment, check, or verification within the goal; do not invent work outside it.
- After compaction or whenever unsure about loop state, run `~/.xloop/bin/xloop status` (it prints `mode`, `recommend`, `quota`, `blocked`, and the active `rule`).

## Four Modes

The main agent (you) decides by its own quota whether to hand out work; the priority list only decides to whom.

- **`mode: active`**: your quota is above its threshold. Work as normal, with built-in subagents if needed.
- **`mode: offload`** (`recommend: <helper>`): your quota is at or below its threshold. Follow the hard offload rule strictly:
  - **Allowed:** plan and brainstorm, write task briefs and notes, read the diff or report, run **one read-only check** per result, and commit.
  - **Forbidden:** write or fix code, rebuild data/outputs, run experiments, search widely, start any built-in subagent except the recommended one, or poll. Send fixes back to a worker.
  - **Waiting:** launch up to `max_parallel` independent background worker(s), then **end the turn immediately** so their completion wakes you.
- **`mode: standby`**: you are almost out of quota, or you should hand out work but no helper is free.
  - **Allowed:** note progress, set the wake-up, and hand out work (brainstorming and reviews too).
  - **Forbidden:** do any of that work yourself, start any built-in subagent except the recommended one, or poll.
  - **Waiting:** set the wake-up first, then **end the turn** once worker(s) are running. If `recommend` is `none`, just end the turn.
- **`mode: paused`**: tell the user why and stop. Don't continue the goal. Run `~/.xloop/bin/xloop resume` only when the user wants the loop to continue.

## Work Cycle

1. Run `~/.xloop/bin/xloop status` before every hand-out (use `--refresh` right after a wake-up).
2. Follow the printed `mode` and `rule`.
3. In `offload` and `standby`, hand tasks to the `recommend` helper.
4. Review the result (in `offload`: read diff/report + one read-only check; send fixes to a worker).
5. Note progress and repeat (or end the turn once background worker(s) are running).

## Handing Out Work

- In `mode: active`, work as normal: do the step yourself or use a built-in subagent.
- In `mode: offload` or `standby`, `xloop status` prints the helper and how to start it:
  - **`(built-in subagent)`**, such as `claude-code:sonnet:built-in`: start your CLI's own subagent with that model. If your CLI cannot choose the model, use `xsession` instead.
  - **`(xsession)`**, such as `codex:gpt-6.3-astra`: split it at the first colon for `--to` and `--model`, and call
  `~/.xsession/bin/xsession --json subagent --to <cli> --model <id> [--effort E] [--write] --cwd DIR --task "..."`
- If your CLI wakes you when a background task finishes, start long workers that way and end your turn. Otherwise wait for them in one blocking call. Never poll.
- Respect `max_parallel`: give parallel `--write` workers separate files or git worktrees; run heavy GPU or memory jobs one at a time.

## Effort Selection

Pick effort per task:
- `low`: chores, searches, summaries, and tasks with exact steps.
- `medium`: normal work (default).
- `high`: hard code changes, tricky debugging, or important reviews.
- `xhigh`: only after a failure at `high`.
- `max`: brainstorming when stuck, or a decision that much depends on.

What the user says about effort wins over this list. If a helper does not have the level, use its highest one.

How to pass it depends on how the helper starts:
- **`(xsession)`**: add `--effort <level>`. For Antigravity models, append the level to the model name instead (`gemini-4-neon` -> `gemini-4-neon-medium`).
- **`(built-in subagent)`**: use your CLI's own effort setting when starting it, if it has one.

## Errors and Cooldowns

- When a worker fails, record it with `~/.xloop/bin/xloop cooldown <helper|main> --kind <kind> [--reset-at ISO] [--reason "..."]` and move to the next entry:
  - Quota or rate limit -> `quota_5h` or `quota_weekly`
  - Login or auth failure -> `auth`
  - Timeout or network failure -> `transient`
- After a failed `--write` task, check `git status` and `git diff --stat` before retrying.
- After 2 failures on one CLI or 3 overall on the same direction, change direction.

## Standby and Wake-ups

- On `mode: standby`, set **one** wake-up at the printed time before anything else; if it is already set, keep it.
  - **Claude Code**: one-shot `CronCreate` with the printed 5-field local cron.
  - **Antigravity**: one-shot `schedule` with `CronExpression`, `MaxIterations: 1`, `ExactTiming: true`.
  - **Codex**: use the sleep tool inside the turn (an idle Codex session cannot wake itself).
- Also set a backup wake-up when the only running thing is a process that never ends (such as a dev server).

## Safety

- The loop grants no extra permission. Skip and note anything destructive, public, paid, or needing user approval, and go on with other safe work.
