#!/usr/bin/env python3
"""Claude Code hook for xloop (UserPromptSubmit and Stop).

Reads hook JSON on stdin, reads state.json only, never writes, never runs a
subprocess, prints JSON, and always exits 0.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any


def _state_path() -> Path:
    """Return path to xloop state.json."""
    raw = os.environ.get("XLOOP_HOME", "").strip()
    home = Path(raw).expanduser() if raw else Path.home() / ".xloop"
    return home / "state.json"


def _format_wake_local(wake_iso: str | None) -> tuple[str, str, bool]:
    """Convert UTC ISO wake_at to (local_time_str, 5-field local cron, is_past)."""
    if not wake_iso or not isinstance(wake_iso, str):
        return ("", "", False)
    text = wake_iso.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return ("", "", False)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    is_past = dt.astimezone(timezone.utc) <= datetime.now(timezone.utc)
    local_dt = dt.astimezone()
    tz_label = local_dt.strftime("%Z") or local_dt.strftime("%z")
    local_str = f"{local_dt.strftime('%Y-%m-%d %H:%M')} {tz_label}".strip()
    cron = f"{local_dt.minute} {local_dt.hour} {local_dt.day} {local_dt.month} *"
    return (local_str, cron, is_past)


def _one_line(text: Any) -> str:
    """Collapse whitespace/newlines to keep context on a single line."""
    return " ".join(str(text or "").split())


def handle_hook(payload: Any) -> dict[str, Any]:
    """Process parsed hook payload and return JSON response dict."""
    if not isinstance(payload, dict):
        return {}
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return {}
    event = payload.get("hook_event_name")
    if event not in ("UserPromptSubmit", "Stop"):
        return {}

    state_file = _state_path()
    if not state_file.exists():
        return {}
    state = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        return {}
    sessions = state.get("sessions")
    if not isinstance(sessions, dict):
        return {}
    session = sessions.get(f"claude-code:{session_id}")
    if not isinstance(session, dict):
        return {}

    goal = _one_line(session.get("goal", ""))
    mode = str(session.get("mode") or "active")
    recommend = session.get("recommend")
    wake_local, cron, wake_past = _format_wake_local(session.get("wake_at"))
    reason_text = _one_line(session.get("reason", ""))

    if event == "UserPromptSubmit":
        if mode == "standby" and wake_past:
            detail = "wake time reached: run `~/.xloop/bin/xloop status --refresh` now"
        elif mode == "standby" and wake_local:
            detail = f"wake: {wake_local} (cron: {cron})"
        elif mode == "paused" and reason_text:
            detail = f"reason: {reason_text}"
        else:
            rec_label = "self (built-in subagent)" if recommend == "self" else str(recommend or "none")
            detail = f"recommend: {rec_label}"
        ctx = (
            f"xloop on | goal: {goal} | mode: {mode} | {detail} | "
            "run `~/.xloop/bin/xloop status` before handing out work; `~/.xloop/bin/xloop off` only when the user asks"
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": ctx,
            }
        }

    # Stop event
    if mode == "paused":
        return {}
    bg_tasks = payload.get("background_tasks")
    crons = payload.get("session_crons")
    if (isinstance(bg_tasks, list) and len(bg_tasks) > 0) or (
        isinstance(crons, list) and len(crons) > 0
    ):
        return {}

    if mode == "standby":
        if wake_past:
            msg = f"the wake time for goal '{goal}' has passed: run `~/.xloop/bin/xloop status --refresh` and follow it"
        elif wake_local and cron:
            msg = (
                f"xloop is in standby for goal '{goal}'. "
                f"Create a one-shot wake-up at {wake_local} (cron: {cron}) and then stop."
            )
        else:
            msg = (
                f"xloop is in standby for goal '{goal}'. "
                "Run `~/.xloop/bin/xloop status` to get the wake time, create a one-shot wake-up, and then stop."
            )
        return {"decision": "block", "reason": msg}

    msg = (
        f"xloop is active for goal '{goal}'. Carry on with the goal "
        "(run `~/.xloop/bin/xloop status` before handing out work). "
        "You may stop only when a worker is running or a wake-up is set."
    )
    return {"decision": "block", "reason": msg}


def main() -> int:
    """Read stdin JSON, print hook JSON response, and always exit 0."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = handle_hook(payload)
        print(json.dumps(result))
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
