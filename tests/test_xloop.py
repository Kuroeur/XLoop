"""Tests for xloop CLI, pure decision logic, and Claude Code hook."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
XLOOP_BIN = REPO_ROOT / "bin" / "xloop"
HOOK_BIN = REPO_ROOT / "hooks" / "claude_code.py"


def load_module(name: str, path: Path):
    """Load a Python script (with or without .py suffix) as a module."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


xloop = load_module("xloop_mod", XLOOP_BIN)
hook = load_module("claude_code_hook", HOOK_BIN)

NOW = datetime(2030, 1, 1, 10, 0, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    """Format UTC datetime with trailing Z."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def make_group(
    name: str,
    pct_5h: float,
    pct_weekly: float,
    reset_5h: str | None = None,
    reset_weekly: str | None = None,
    reset_passed_5h: bool = False,
    reset_passed_weekly: bool = False,
) -> dict:
    """Build a quota group fixture."""
    return {
        "name": name,
        "status": "ok",
        "windows": [
            {
                "window": "5h",
                "remaining_pct": pct_5h,
                "reset_at": iso(NOW + timedelta(hours=2)) if reset_5h is None else reset_5h,
                "reset_passed": reset_passed_5h,
            },
            {
                "window": "weekly",
                "remaining_pct": pct_weekly,
                "reset_at": iso(NOW + timedelta(hours=6)) if reset_weekly is None else reset_weekly,
                "reset_passed": reset_passed_weekly,
            },
        ],
    }


def make_state(
    quota_data: dict | None = None,
    config: dict | None = None,
    cooldowns: dict | None = None,
    lookup_failures: dict | None = None,
    latches: dict | None = None,
    updated_at: str | None = None,
) -> dict:
    """Build a clean state dict for pure decide() tests."""
    state = xloop.default_state()
    if config:
        state["config"].update(config)
    if quota_data is not None:
        state["quota_cache"] = {
            "updated_at": updated_at or iso(NOW),
            "data": quota_data,
        }
    if cooldowns:
        state["cooldowns"] = cooldowns
    if lookup_failures:
        state["lookup_failures"] = lookup_failures
    if latches:
        state["latches"] = latches
    return state


def all_healthy_quota(main_weekly: float = 8) -> dict:
    """Return quota data where every helper is healthy and Claude Code (main) is in the offload range."""
    return {
        "codex": {"groups": [make_group("Codex", 80, 70)]},
        "antigravity": {
            "groups": [
                make_group("Gemini Models", 80, 70),
                make_group("Claude and GPT models", 80, 70),
            ]
        },
        "claude-code": {"groups": [make_group("claude-code", 80, main_weekly)]},
    }


class TestDecidePure(unittest.TestCase):
    """Tests for the pure decide(state, main_cli, now) function."""

    def test_priority_order_and_max_parallel(self) -> None:
        q = all_healthy_quota()
        state = make_state(q)
        d = xloop.decide(state, "claude-code", NOW)
        self.assertEqual(d["mode"], "offload")
        self.assertEqual(d["recommend"], "codex:gpt-6.3-astra")
        self.assertEqual(d["max_parallel"], {"write": 2, "readonly": 3})

        # Codex blocked -> falls through to antigravity:gemini-4-neon.
        q["codex"]["groups"] = [make_group("Codex", 10, 70)]
        q["antigravity"]["groups"][0] = make_group("Gemini Models", 25, 70)
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual(d["mode"], "offload")
        self.assertEqual(d["recommend"], "antigravity:gemini-4-neon")
        # 5h <= 25 throttles max_parallel to 1/1.
        self.assertEqual(d["max_parallel"], {"write": 1, "readonly": 1})

        # Both helpers blocked -> nobody works, although main still has 8% weekly.
        q["antigravity"]["groups"][0] = make_group("Gemini Models", 10, 70)
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("standby", None))
        self.assertEqual(d["blocked"][0]["entry"], "main")

    def test_main_quota_alone_decides_between_active_and_offload(self) -> None:
        # Above the threshold main works as normal, whether helpers are free or not.
        q = all_healthy_quota(main_weekly=70)
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"], d["blocked"]), ("active", None, []))
        q["codex"]["groups"] = [make_group("Codex", 0, 0)]
        q["antigravity"]["groups"] = [make_group("Gemini Models", 0, 0)]
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("active", None))
        # Main's own low 5h quota throttles its parallel subagents.
        q["claude-code"]["groups"] = [make_group("claude-code", 20, 70)]
        self.assertEqual(xloop.decide(make_state(q), "claude-code", NOW)["max_parallel"], {"write": 1, "readonly": 1})

        # A threshold of 100 always hands out.
        d = xloop.decide(make_state(all_healthy_quota(100), config={"main_offload_weekly_pct": 100}), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("offload", "codex:gpt-6.3-astra"))

    def test_built_in_helper_and_its_own_limit(self) -> None:
        sonnet = "claude-code:sonnet:built-in"
        cfg = {
            "priority": ["codex:gpt-6.3-astra", sonnet],
            "main_offload_weekly_pct": 60,
            "model_config": {sonnet: {"worker_min_weekly_pct": 20}},
        }

        def run(weekly: float, codex_weekly: float = 2, main_cli: str = "claude-code", **kw) -> dict:
            q = all_healthy_quota(weekly)
            q["codex"]["groups"] = [make_group("Codex", 80, codex_weekly)]
            return xloop.decide(make_state(q, config={**cfg, **kw}), main_cli, NOW)

        self.assertEqual(run(61)["mode"], "active")
        self.assertEqual(run(31, codex_weekly=50)["recommend"], "codex:gpt-6.3-astra")
        for weekly, mode, rec in [
            (60, "offload", sonnet),
            (31, "offload", sonnet),
            (20.1, "offload", sonnet),
            (20, "standby", None),
            (5, "standby", None),
        ]:
            d = run(weekly)
            self.assertEqual((d["mode"], d["recommend"]), (mode, rec), weekly)
        # Without its own limit it runs down to the normal 5%.
        self.assertEqual(run(6, model_config={})["recommend"], sonnet)

        # Another CLI runs the loop: the built-in entry is skipped, a plain one is not.
        self.assertEqual(run(80, codex_weekly=50, main_cli="codex", priority=[sonnet])["mode"], "standby")
        d = run(80, codex_weekly=50, main_cli="codex", priority=[sonnet, "claude-code:sonnet"])
        self.assertEqual(d["recommend"], "claude-code:sonnet")

        # The latch of one model's own limit does not block another model on the same quota.
        exact = "claude-code:claude-sonnet-5-6"
        d = run(8, priority=[sonnet, exact])
        self.assertEqual(d["recommend"], exact)
        q = all_healthy_quota(8)
        d2 = xloop.decide(
            make_state(q, config={**cfg, "priority": [sonnet, exact]}, latches=d["latches"]), "claude-code", NOW
        )
        self.assertEqual(d2["recommend"], exact)

    def test_priority_entry_format(self) -> None:
        e = xloop.parse_priority_entry("agy:gemini-4-neon:built-in")
        self.assertEqual((e["raw"], e["built_in"]), ("antigravity:gemini-4-neon:built-in", True))
        self.assertFalse(xloop.parse_priority_entry("claude-code:claude-sonnet-5-6")["built_in"])
        self.assertEqual(xloop.helper_label("claude-code:sonnet:built-in"), "claude-code:sonnet:built-in (built-in subagent)")
        self.assertEqual(xloop.helper_label("codex:gpt-6.3-astra"), "codex:gpt-6.3-astra (xsession)")
        for bad, msg in [
            ("self", "no longer a priority entry"),
            ("claude-code:sonnet:builtin", "expected cli"),
            ("claude-code:built-in", "needs a model"),
            ("claude-code:claude-sonnet-5-6:built-in", "exact version"),
        ]:
            with self.assertRaisesRegex(xloop.XloopError, msg):
                xloop.parse_priority_entry(bad)

    def test_old_setting_names_are_refused(self) -> None:
        with self.assertRaisesRegex(xloop.XloopError, "main_offload_weekly_pct"):
            xloop.decide(make_state(all_healthy_quota(), config={"self_offload_weekly_pct": 60}), "claude-code", NOW)

    def test_either_window_and_boundaries(self) -> None:
        # Worker boundaries: 5h <= 15 blocked, 15.1 ok; weekly <= 5 blocked, 5.1 ok.
        for pct_5h, pct_w, expect_codex in [
            (15, 50, False),
            (15.1, 50, True),
            (50, 5, False),
            (50, 5.1, True),
        ]:
            q = all_healthy_quota()
            q["codex"]["groups"] = [make_group("Codex", pct_5h, pct_w)]
            d = xloop.decide(make_state(q), "claude-code", NOW)
            self.assertEqual(d["recommend"] == "codex:gpt-6.3-astra", expect_codex)

        # main_offload boundaries: 5h <= 15 or weekly <= 10 hands out.
        for pct_5h, pct_w, expect_active in [
            (15, 50, False),
            (15.1, 50, True),
            (50, 10, False),
            (50, 10.1, True),
        ]:
            q = all_healthy_quota()
            q["claude-code"]["groups"] = [make_group("claude-code", pct_5h, pct_w)]
            d = xloop.decide(make_state(q), "claude-code", NOW)
            self.assertEqual(d["mode"], "active" if expect_active else "offload")

        # main_standby boundaries: 5h <= 5 or weekly <= 5 triggers standby even when codex is free.
        for pct_5h, pct_w, expect_standby in [
            (5, 50, True),
            (5.1, 50, False),
            (50, 5, True),
            (50, 5.1, False),
        ]:
            q = all_healthy_quota()
            q["claude-code"]["groups"] = [make_group("claude-code", pct_5h, pct_w)]
            d = xloop.decide(make_state(q), "claude-code", NOW)
            self.assertEqual(d["mode"] == "standby", expect_standby)

    def test_main_standby_waits_for_main_even_when_codex_free(self) -> None:
        q = all_healthy_quota()
        self_reset = NOW + timedelta(hours=1, minutes=20)
        q["claude-code"]["groups"] = [make_group("claude-code", 4, 80, reset_5h=iso(self_reset))]
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual(d["mode"], "standby")
        self.assertEqual(d["recommend"], "codex:gpt-6.3-astra")
        self.assertEqual(d["wake_at"], iso(self_reset + timedelta(minutes=1)))

    def test_standby_recommends_free_worker_only_while_main_can_act(self) -> None:
        q = all_healthy_quota()
        q["claude-code"]["groups"] = [make_group("claude-code", 4, 70)]
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("standby", "codex:gpt-6.3-astra"))
        self.assertIsNotNone(d["wake_at"])
        self.assertEqual(d["max_parallel"], {"write": 2, "readonly": 3})

        # First worker blocked -> next one, throttled when its own 5h quota is low.
        q["codex"]["groups"] = [make_group("Codex", 10, 70)]
        q["antigravity"]["groups"][0] = make_group("Gemini Models", 20, 70)
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("standby", "antigravity:gemini-4-neon"))
        self.assertEqual(d["max_parallel"], {"write": 1, "readonly": 1})

        # No free worker -> nothing to recommend.
        q["antigravity"]["groups"][0] = make_group("Gemini Models", 10, 70)
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("standby", None))

        # Self really cut off (cooldown) -> only sleep, even with free workers.
        state = make_state(all_healthy_quota())
        state["cooldowns"] = {
            "claude-code": {"kind": "quota_5h", "until": iso(NOW + timedelta(hours=1)), "count": 1}
        }
        d = xloop.decide(state, "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("standby", None))

        # Too long to wait -> still paused, without a recommendation.
        q = all_healthy_quota()
        q["claude-code"]["groups"] = [make_group("claude-code", 80, 4)]
        state = make_state(q)
        state["config"] = {**state.get("config", {}), "max_wait_hours": 0.01}
        d = xloop.decide(state, "claude-code", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("paused", None))

    def test_unknown_main_does_not_trigger_standby(self) -> None:
        q = all_healthy_quota()
        q["claude-code"] = {"groups": []}
        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual(d["mode"], "offload")
        self.assertEqual(d["recommend"], "codex:gpt-6.3-astra")

        # No free helper and main unknown: main does not count as available.
        q["codex"] = {"groups": []}
        d2 = xloop.decide(make_state(q, config={"priority": ["codex:gpt-6.3-astra"]}), "claude-code", NOW)
        self.assertEqual(d2["mode"], "standby")

    def test_main_between_limits_with_no_workers_waits_for_earliest(self) -> None:
        q = all_healthy_quota()
        codex_reset = NOW + timedelta(hours=1, minutes=5)
        agy_reset = NOW + timedelta(hours=3)
        self_reset = NOW + timedelta(hours=2)
        q["codex"]["groups"] = [make_group("Codex", 10, 80, reset_5h=iso(codex_reset))]
        q["antigravity"]["groups"][0] = make_group("Gemini Models", 10, 80, reset_5h=iso(agy_reset))
        # Self is between standby (5) and offload (15) -> not standby-blocked, blocked as executor.
        q["claude-code"]["groups"] = [make_group("claude-code", 10, 80, reset_5h=iso(self_reset))]

        d = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual(d["mode"], "standby")
        # Earliest ready_at across all entries is codex_reset (1h05m -> wake 11:06).
        self.assertEqual(d["wake_at"], iso(codex_reset + timedelta(minutes=1)))

        # If self resets earlier than workers, wait for self's offload reset.
        early_self = NOW + timedelta(minutes=40)
        q["claude-code"]["groups"] = [make_group("claude-code", 10, 80, reset_5h=iso(early_self))]
        d2 = xloop.decide(make_state(q), "claude-code", NOW)
        self.assertEqual(d2["mode"], "standby")
        self.assertEqual(d2["wake_at"], iso(early_self + timedelta(minutes=1)))

    def test_reset_passed_and_past_reset_at_count_as_100_and_drop_latch(self) -> None:
        q = all_healthy_quota()
        q["codex"]["groups"] = [
            make_group("Codex", 0, 0, reset_5h=iso(NOW + timedelta(hours=2)), reset_passed_5h=True, reset_weekly=iso(NOW - timedelta(seconds=5)))
        ]
        latches = {
            "codex:codex|5h|worker": {"reset_at": iso(NOW + timedelta(hours=2))},
            "codex:codex|weekly|worker": {"reset_at": iso(NOW - timedelta(seconds=5))},
        }
        d = xloop.decide(make_state(q, latches=latches), "claude-code", NOW)
        self.assertEqual(d["mode"], "offload")
        self.assertEqual(d["recommend"], "codex:gpt-6.3-astra")
        # Effective 5h is 100% (>25), so full max_parallel.
        self.assertEqual(d["max_parallel"], {"write": 2, "readonly": 3})
        self.assertNotIn("codex:codex|5h|worker", d["latches"])
        self.assertNotIn("codex:codex|weekly|worker", d["latches"])

    def test_hysteresis_latch_and_release(self) -> None:
        q = all_healthy_quota()
        reset_t = NOW + timedelta(hours=2)
        q["codex"]["groups"] = [make_group("Codex", 15, 80, reset_5h=iso(reset_t))]
        s1 = make_state(q)
        d1 = xloop.decide(s1, "claude-code", NOW)
        self.assertEqual(d1["recommend"], "antigravity:gemini-4-neon")
        self.assertIn("codex:codex|5h|worker", d1["latches"])
        # Pure function must not mutate input state.
        self.assertEqual(s1["latches"], {})

        # Rises to 19 (< 15 + 5): still blocked by latch.
        q["codex"]["groups"] = [make_group("Codex", 19, 80, reset_5h=iso(reset_t))]
        d2 = xloop.decide(make_state(q, latches=d1["latches"]), "claude-code", NOW)
        self.assertEqual(d2["recommend"], "antigravity:gemini-4-neon")
        self.assertIn("codex:codex|5h|worker", d2["latches"])

        # Rises to 20 (>= 15 + 5): unlatches and becomes available.
        q["codex"]["groups"] = [make_group("Codex", 20, 80, reset_5h=iso(reset_t))]
        d3 = xloop.decide(make_state(q, latches=d2["latches"]), "claude-code", NOW)
        self.assertEqual(d3["recommend"], "codex:gpt-6.3-astra")
        self.assertNotIn("codex:codex|5h|worker", d3["latches"])

        # Also releases when latch's recorded reset_at is past, even if new window is 18%.
        later = reset_t + timedelta(minutes=1)
        q["codex"]["groups"] = [make_group("Codex", 18, 80, reset_5h=iso(later + timedelta(hours=5)))]
        d4 = xloop.decide(make_state(q, latches=d2["latches"]), "claude-code", later)
        self.assertEqual(d4["recommend"], "codex:gpt-6.3-astra")
        self.assertNotIn("codex:codex|5h|worker", d4["latches"])

    def test_missing_reset_at_defaults_to_now_plus_30m(self) -> None:
        q = {
            "codex": {"groups": [make_group("Codex", 10, 80, reset_5h="")]},
            "claude-code": {"groups": [make_group("claude-code", 80, 8)]},
        }
        d = xloop.decide(make_state(q, config={"priority": ["codex:gpt-6.3-astra"]}), "claude-code", NOW)
        self.assertEqual(d["mode"], "standby")
        # now + 30m = 10:30, +60s = 10:31.
        self.assertEqual(d["wake_at"], iso(NOW + timedelta(minutes=31)))

    def test_antigravity_group_choice_alias_and_bad_model(self) -> None:
        q = all_healthy_quota()
        q["antigravity"]["groups"] = [
            make_group("Gemini Models", 10, 80),
            make_group("Claude and GPT models", 90, 90),
        ]
        d = xloop.decide(
            make_state(q, config={"priority": ["agy:gemini-4-neon", "agy:claude-sonnet-4"]}),
            "claude-code",
            NOW,
        )
        self.assertEqual(d["mode"], "offload")
        self.assertEqual(d["recommend"], "antigravity:claude-sonnet-4")

        # Missing wanted group -> unknown (not active).
        q["antigravity"]["groups"] = [make_group("Gemini Models", 90, 90)]
        d2 = xloop.decide(
            make_state(q, config={"priority": ["antigravity:claude-sonnet-4"]}),
            "claude-code",
            NOW,
        )
        self.assertEqual(d2["mode"], "standby")

        # Missing or invalid model on antigravity is a config error.
        for bad in ("antigravity", "agy", "antigravity:gpt-4o"):
            with self.assertRaises(xloop.XloopError):
                xloop.decide(make_state(q, config={"priority": [bad]}), "claude-code", NOW)

    def test_helper_on_the_main_agents_own_cli(self) -> None:
        # Codex runs the loop: at 8% weekly it hands out (<=10), and its own model is a normal helper (>5).
        cfg = {"priority": ["codex:gpt-6.3-astra", "antigravity:gemini-4-neon"]}
        q = all_healthy_quota()
        q["codex"]["groups"] = [make_group("Codex", 80, 8)]
        d = xloop.decide(make_state(q, config=cfg), "codex", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("offload", "codex:gpt-6.3-astra"))
        q["codex"]["groups"] = [make_group("Codex", 80, 50)]
        self.assertEqual(xloop.decide(make_state(q, config=cfg), "codex", NOW)["mode"], "active")

        # Antigravity runs the loop: its Gemini quota decides, its Claude quota is separate.
        q["antigravity"]["groups"] = [
            make_group("Gemini Models", 12, 80),
            make_group("Claude and GPT models", 80, 8),
        ]
        cfg = {"priority": ["antigravity:gemini-4-neon", "antigravity:claude-sonnet-4"]}
        d = xloop.decide(make_state(q, config=cfg), "antigravity", NOW)
        self.assertEqual((d["mode"], d["recommend"]), ("offload", "antigravity:claude-sonnet-4"))

    def test_unknown_lookup_backoff(self) -> None:
        q = {"claude-code": {"groups": [make_group("claude-code", 80, 8)]}}
        for count, expected_min in [(1, 5), (2, 15), (3, 30), (5, 30)]:
            lf = {"codex:codex": {"count": count, "failed_at": iso(NOW)}}
            d = xloop.decide(
                make_state(q, config={"priority": ["codex:gpt-6.3-astra"]}, lookup_failures=lf),
                "claude-code",
                NOW,
            )
            self.assertEqual(d["mode"], "standby")
            # ready_at = NOW + expected_min; wake_at = ready_at + 1 min (none hit :00 or :30 since 6, 16, 31).
            self.assertEqual(d["wake_at"], iso(NOW + timedelta(minutes=expected_min + 1)))

    def test_cooldown_override_expiry_and_auth_pause(self) -> None:
        q = all_healthy_quota()
        cd_until = NOW + timedelta(minutes=20)
        # Whole-CLI cooldown overrides healthy quota.
        state = make_state(
            q,
            config={"priority": ["codex:gpt-6.3-astra"]},
            cooldowns={"codex": {"kind": "transient", "until": iso(cd_until)}},
        )
        d = xloop.decide(state, "claude-code", NOW)
        self.assertEqual(d["mode"], "standby")
        self.assertEqual(d["wake_at"], iso(cd_until + timedelta(minutes=1)))

        # Expired cooldown no longer blocks.
        d_exp = xloop.decide(state, "claude-code", cd_until + timedelta(seconds=1))
        self.assertEqual(d_exp["mode"], "offload")
        self.assertEqual(d_exp["recommend"], "codex:gpt-6.3-astra")

        # Auth cooldown on the only helper -> wait for main itself; paused if main also needs a login.
        d_wait = xloop.decide(
            make_state(
                q,
                config={"priority": ["codex:gpt-6.3-astra"]},
                cooldowns={"codex": {"kind": "auth", "until": None}},
            ),
            "claude-code",
            NOW,
        )
        self.assertEqual((d_wait["mode"], d_wait["wake_at"]), ("standby", iso(NOW + timedelta(hours=6, minutes=1))))
        state_auth = make_state(
            q,
            config={"priority": ["codex:gpt-6.3-astra"]},
            cooldowns={k: {"kind": "auth", "until": None} for k in ("codex", "claude-code")},
        )
        d_auth = xloop.decide(state_auth, "claude-code", NOW)
        self.assertEqual(d_auth["mode"], "paused")
        self.assertIsNone(d_auth["wake_at"])

        # Cooldown on self triggers Step 1 (wait for self even when codex is free).
        self_cd = make_state(
            q,
            cooldowns={"claude-code:claude-code": {"kind": "quota_5h", "until": iso(cd_until)}},
        )
        d_self = xloop.decide(self_cd, "claude-code", NOW)
        self.assertEqual(d_self["mode"], "standby")
        self.assertEqual(d_self["wake_at"], iso(cd_until + timedelta(minutes=1)))

    def test_over_max_wait_hours_pauses(self) -> None:
        q = all_healthy_quota()
        q["claude-code"]["groups"] = [make_group("claude-code", 80, 8, reset_weekly=iso(NOW + timedelta(days=3)))]
        far = NOW + timedelta(hours=12, minutes=1)
        q["codex"]["groups"] = [make_group("Codex", 5, 50, reset_5h=iso(far))]
        d = xloop.decide(make_state(q, config={"priority": ["codex:gpt-6.3-astra"]}), "claude-code", NOW)
        self.assertEqual(d["mode"], "paused")
        self.assertIn("max_wait_hours", d["reason"])

        # Exactly 12h is still standby.
        exact = NOW + timedelta(hours=12)
        q["codex"]["groups"] = [make_group("Codex", 5, 50, reset_5h=iso(exact))]
        d2 = xloop.decide(make_state(q, config={"priority": ["codex:gpt-6.3-astra"]}), "claude-code", NOW)
        self.assertEqual(d2["mode"], "standby")

    def test_wake_minute_rounding_and_avoid_0_and_30(self) -> None:
        # 10:28:30 + 60s = 10:29:30 -> ceil 10:30:00 -> skip :30 -> 10:31:00.
        self.assertEqual(
            xloop.compute_wake_at(datetime(2030, 1, 1, 10, 28, 30, tzinfo=timezone.utc), NOW),
            datetime(2030, 1, 1, 10, 31, 0, tzinfo=timezone.utc),
        )
        # 10:59:00 + 60s = 11:00:00 -> skip :00 -> 11:01:00.
        self.assertEqual(
            xloop.compute_wake_at(datetime(2030, 1, 1, 10, 59, 0, tzinfo=timezone.utc), NOW),
            datetime(2030, 1, 1, 11, 1, 0, tzinfo=timezone.utc),
        )
        # Past ready_at -> at least now + 60s (10:01:00).
        self.assertEqual(
            xloop.compute_wake_at(NOW - timedelta(minutes=5), NOW),
            datetime(2030, 1, 1, 10, 1, 0, tzinfo=timezone.utc),
        )
        # Fractional second rounds up to next whole minute.
        self.assertEqual(
            xloop.compute_wake_at(datetime(2030, 1, 1, 10, 5, 1, tzinfo=timezone.utc), NOW),
            datetime(2030, 1, 1, 10, 7, 0, tzinfo=timezone.utc),
        )

    def test_wake_skip_uses_local_minute(self) -> None:
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Kathmandu"  # UTC+05:45
            time.tzset()
            # 10:14Z + 60s = 10:15Z -> local 16:00 -> skip local :00 -> 10:16Z.
            self.assertEqual(
                xloop.compute_wake_at(datetime(2030, 1, 1, 10, 14, 0, tzinfo=timezone.utc), NOW),
                datetime(2030, 1, 1, 10, 16, 0, tzinfo=timezone.utc),
            )
            # 10:44Z + 60s = 10:45Z -> local 16:30 -> skip local :30 -> 10:46Z.
            self.assertEqual(
                xloop.compute_wake_at(datetime(2030, 1, 1, 10, 44, 0, tzinfo=timezone.utc), NOW),
                datetime(2030, 1, 1, 10, 46, 0, tzinfo=timezone.utc),
            )
            # 10:29Z + 60s = 10:30Z -> local 16:15 (not :00/:30) -> keep 10:30Z.
            self.assertEqual(
                xloop.compute_wake_at(datetime(2030, 1, 1, 10, 29, 0, tzinfo=timezone.utc), NOW),
                datetime(2030, 1, 1, 10, 30, 0, tzinfo=timezone.utc),
            )
            # 10:59Z + 60s = 11:00Z -> local 16:45 (not :00/:30) -> keep 11:00Z.
            self.assertEqual(
                xloop.compute_wake_at(datetime(2030, 1, 1, 10, 59, 0, tzinfo=timezone.utc), NOW),
                datetime(2030, 1, 1, 11, 0, 0, tzinfo=timezone.utc),
            )
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


class TestCLI(unittest.TestCase):
    """End-to-end CLI tests using a temp XLOOP_HOME and fake XSESSION_BIN."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "xloop_home"
        self.fake_xsession = Path(self.tmp.name) / "fake_xsession"
        self.quota_file = Path(self.tmp.name) / "quota.json"
        self.count_file = Path(self.tmp.name) / "calls.txt"
        self._write_fake_xsession()
        self._set_quota(all_healthy_quota())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_fake_xsession(self, exit_code: int = 0, raw_stdout: str | None = None) -> None:
        script = f"""#!/usr/bin/env python3
import pathlib, sys
pathlib.Path({str(self.count_file)!r}).open("a").write("call\\n")
"""
        if raw_stdout is not None:
            script += f"sys.stdout.write({raw_stdout!r})\nsys.exit({exit_code})\n"
        else:
            script += (
                f"sys.stdout.write(pathlib.Path({str(self.quota_file)!r}).read_text())\n"
                f"sys.exit({exit_code})\n"
            )
        self.fake_xsession.write_text(script, encoding="utf-8")
        self.fake_xsession.chmod(0o755)

    def _set_quota(self, data: dict) -> None:
        self.quota_file.write_text(json.dumps(data), encoding="utf-8")

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.tmp.name,
            "XLOOP_HOME": str(self.home),
            "XSESSION_BIN": str(self.fake_xsession),
        }
        if extra:
            env.update(extra)
        return env

    def _run(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(XLOOP_BIN), *args],
            env=self._env(env_extra),
            capture_output=True,
            text=True,
            check=False,
        )

    def _call_count(self) -> int:
        if not self.count_file.exists():
            return 0
        return len(self.count_file.read_text(encoding="utf-8").splitlines())

    def test_on_status_ttl_off_and_permissions(self) -> None:
        # Undetectable caller on non-status commands still exits 1.
        r_no_on = self._run("on", "g")
        self.assertEqual(r_no_on.returncode, 1)
        self.assertIn("--main", r_no_on.stderr)
        r_no_off = self._run("off")
        self.assertEqual(r_no_off.returncode, 1)
        self.assertIn("--main", r_no_off.stderr)

        # Plain-terminal status with no state prints no active sessions, exit 0, no quota lookup.
        r_empty = self._run("status")
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        self.assertEqual(r_empty.stdout.strip(), "xloop: no active sessions")
        self.assertEqual(self._call_count(), 0)
        self.assertFalse((self.home / "state.json").exists())

        # First on without goal exits 1.
        r_nogoal = self._run("on", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_nogoal.returncode, 1)

        # Turn on with goal (collapses whitespace).
        r_on = self._run("on", "  ship\n\tv1  ", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_on.returncode, 0, r_on.stderr)
        self.assertIn("xloop: on | goal: ship v1", r_on.stdout)
        self.assertIn("mode: offload | recommend: codex:gpt-6.3-astra", r_on.stdout)
        self.assertIn("quota: main 5h 80%/wk 8%", r_on.stdout)
        self.assertIn("rule: allowed: plan", r_on.stdout)
        saved = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["sessions"]["claude-code:s1"]["rule"], xloop.MODE_RULES["offload"])
        self.assertEqual(self._call_count(), 1)

        # Whitespace-only goal is an error and must not change stored goal.
        r_blank = self._run("on", " \t\n ", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_blank.returncode, 1)
        self.assertEqual(self._call_count(), 1)
        state_after_blank = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state_after_blank["sessions"]["claude-code:s1"]["goal"], "ship v1")

        # state.json has mode 0600 and full default config.
        state_path = self.home / "state.json"
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for key in xloop.DEFAULT_CONFIG:
            self.assertIn(key, state["config"])

        # Re-running on without goal keeps old goal.
        r_on2 = self._run("on", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_on2.returncode, 0, r_on2.stderr)
        self.assertIn("goal: ship v1", r_on2.stdout)
        self.assertEqual(self._call_count(), 2)

        # status within TTL does NOT call xsession again.
        r_st = self._run("status", "--json", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertEqual(self._call_count(), 2)
        payload = json.loads(r_st.stdout)
        self.assertTrue(payload["active"])
        self.assertEqual(payload["mode"], "offload")
        self.assertEqual(payload["recommend"], "codex:gpt-6.3-astra")
        self.assertIn("main 5h 80%/wk 8%", payload["quota_line"])
        self.assertIn("allowed: plan", payload["rule"])

        # status --refresh calls xsession.
        r_ref = self._run("status", "--refresh", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_ref.returncode, 0, r_ref.stderr)
        self.assertEqual(self._call_count(), 3)

        # off works even if xsession binary is missing.
        r_off = self._run(
            "off",
            env_extra={"CLAUDE_CODE_SESSION_ID": "s1", "XSESSION_BIN": "/nonexistent/xsession"},
        )
        self.assertEqual(r_off.returncode, 0, r_off.stderr)

        # status works when off.
        r_off_st = self._run("status", env_extra={"CLAUDE_CODE_SESSION_ID": "s1"})
        self.assertEqual(r_off_st.returncode, 0, r_off_st.stderr)
        self.assertIn("xloop: off", r_off_st.stdout)

    def test_plain_terminal_status_lists_sessions_without_quota_or_mutation(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        wake_iso = "2030-01-01T12:15:00Z"
        wake_local, _ = xloop.format_local_wake(wake_iso)
        sessions = {
            "claude-code:1234567890abcdef": {
                "goal": "ship v1",
                "mode": "active",
                "recommend": None,
                "wake_at": None,
                "reason": None,
            },
            "codex:abcdef123456": {
                "goal": "wait task",
                "mode": "standby",
                "recommend": None,
                "wake_at": wake_iso,
                "reason": "all blocked",
            },
            "antigravity:short": {
                "goal": "fix auth",
                "mode": "paused",
                "recommend": None,
                "wake_at": None,
                "reason": "auth expired",
            },
        }
        state_path = self.home / "state.json"
        raw_state = json.dumps({"sessions": sessions}, indent=2)
        state_path.write_text(raw_state, encoding="utf-8")

        r = self._run("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._call_count(), 0)
        self.assertEqual(state_path.read_text(encoding="utf-8"), raw_state)
        lines = r.stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "antigravity:short | paused | auth expired | fix auth",
                "claude-code:12345678 | active | work as normal | ship v1",
                f"codex:abcdef12 | standby | wake {wake_local} | wait task",
            ],
        )

        r_json = self._run("status", "--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        self.assertEqual(json.loads(r_json.stdout), sessions)
        self.assertEqual(self._call_count(), 0)

    def test_cooldown_kinds_clear_and_invalid_reset_at(self) -> None:
        future_5h = iso(datetime.now(timezone.utc) + timedelta(hours=3))
        future_w_g = iso(datetime.now(timezone.utc) + timedelta(hours=4))
        future_w_c = iso(datetime.now(timezone.utc) + timedelta(hours=8))
        q = {
            "codex": {"groups": [make_group("Codex", 80, 80, reset_5h=future_5h)]},
            "antigravity": {
                "groups": [
                    make_group("Gemini Models", 80, 80, reset_weekly=future_w_g),
                    make_group("Claude and GPT models", 80, 80, reset_weekly=future_w_c),
                ]
            },
            "claude-code": {"groups": [make_group("claude-code", 80, 8)]},
        }
        self._set_quota(q)
        env = {"CLAUDE_CODE_SESSION_ID": "s1"}
        self.assertEqual(self._run("on", "test cd", env_extra=env).returncode, 0)
        calls_after_on = self._call_count()

        # Invalid --reset-at exits 1.
        r_bad = self._run("cooldown", "codex", "--kind", "transient", "--reset-at", "not-a-date", env_extra=env)
        self.assertEqual(r_bad.returncode, 1)

        # quota_5h uses cached reset_at without calling xsession.
        r_cd1 = self._run("cooldown", "codex:gpt-6.3-astra", "--kind", "quota_5h", env_extra=env)
        self.assertEqual(r_cd1.returncode, 0, r_cd1.stderr)
        self.assertEqual(self._call_count(), calls_after_on)
        self.assertIn("antigravity:gemini-4-neon", r_cd1.stdout)
        state = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["cooldowns"]["codex:codex"]["until"], future_5h)

        # Whole-CLI quota_weekly picks latest weekly reset_at across antigravity's groups.
        r_cd2 = self._run("cooldown", "antigravity", "--kind", "quota_weekly", env_extra=env)
        self.assertEqual(r_cd2.returncode, 0, r_cd2.stderr)
        self.assertIn("mode: standby | recommend: none", r_cd2.stdout)
        state = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["cooldowns"]["antigravity"]["until"], future_w_c)

        # Explicit --reset-at and transient backoff progression.
        explicit = iso(datetime.now(timezone.utc) + timedelta(hours=1))
        r_cd3 = self._run(
            "cooldown", "codex", "--kind", "transient", "--reset-at", explicit, env_extra=env
        )
        self.assertEqual(r_cd3.returncode, 0)
        state = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["cooldowns"]["codex"]["until"], explicit)

        # Repeated transient without --reset-at advances backoff from 5 -> 15 -> 30.
        r_t1 = self._run("cooldown", "agy:claude-sonnet-4", "--kind", "transient", env_extra=env)
        self.assertEqual(r_t1.returncode, 0)
        s_t1 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(s_t1["cooldowns"]["antigravity:claude"]["count"], 1)
        r_t2 = self._run("cooldown", "agy:claude-sonnet-4", "--kind", "transient", env_extra=env)
        self.assertEqual(r_t2.returncode, 0)
        s_t2 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(s_t2["cooldowns"]["antigravity:claude"]["count"], 2)

        # clear bare CLI removes both CLI and its group cooldowns.
        r_clr = self._run("clear", "antigravity", env_extra=env)
        self.assertEqual(r_clr.returncode, 0)
        s_clr = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("antigravity", s_clr["cooldowns"])
        self.assertNotIn("antigravity:claude", s_clr["cooldowns"])
        self.assertIn("codex", s_clr["cooldowns"])

        # `main` is the main agent; a one-off failure of a helper on the same quota does not block main.
        sonnet = "claude-code:sonnet:built-in"
        for target, kind, key in [
            (sonnet, "transient", sonnet),
            (sonnet, "quota_5h", "claude-code:claude-code"),
            ("main", "transient", "claude-code:claude-code"),
        ]:
            r_m = self._run("cooldown", target, "--kind", kind, "--reset-at", explicit, env_extra=env)
            self.assertEqual(r_m.returncode, 0, r_m.stderr)
            s_m = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
            self.assertIn(key, s_m["cooldowns"])
            self.assertEqual("main agent blocked" in str(s_m["sessions"]["claude-code:s1"]["reason"]), key != sonnet)
            self.assertEqual(self._run("clear", target, env_extra=env).returncode, 0)
            s_m = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
            self.assertNotIn(key, s_m["cooldowns"])
        self.assertEqual(self._run("cooldown", "self", "--kind", "transient", env_extra=env).returncode, 1)

        # clear all removes everything.
        self.assertEqual(self._run("clear", "all", env_extra=env).returncode, 0)
        s_all = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(s_all["cooldowns"], {})
        self.assertEqual(s_all["lookup_failures"], {})
        self.assertEqual(s_all["latches"], {})

    def test_cooldown_backoff_resets_after_60_min_and_caller_env_precedence(self) -> None:
        env = {"CLAUDE_CODE_SESSION_ID": "s1"}
        self.assertEqual(self._run("on", "g", env_extra=env).returncode, 0)

        # Seed a cooldown whose `until` is 65 minutes in the past with count=3.
        state_path = self.home / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["cooldowns"]["codex"] = {
            "kind": "transient",
            "until": iso(datetime.now(timezone.utc) - timedelta(minutes=65)),
            "reason": "old",
            "count": 3,
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

        r = self._run("cooldown", "codex", "--kind", "transient", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        state2 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state2["cooldowns"]["codex"]["count"], 1)

        # Caller env var precedence: ANTIGRAVITY > CODEX_THREAD > CODEX_SESSION > CLAUDE_CODE.
        r_agy = self._run(
            "on",
            "agy goal",
            env_extra={
                "ANTIGRAVITY_CONVERSATION_ID": "a1",
                "CODEX_THREAD_ID": "c1",
                "CLAUDE_CODE_SESSION_ID": "k1",
            },
        )
        self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
        state3 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("antigravity:a1", state3["sessions"])

        # Missing config keys fall back to defaults.
        state3["config"] = {"worker_min_5h_pct": 20}
        state_path.write_text(json.dumps(state3), encoding="utf-8")
        r_st = self._run("status", "--json", env_extra=env)
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertEqual(json.loads(r_st.stdout)["max_parallel"], {"write": 2, "readonly": 3})

    def test_total_quota_failure_records_and_recovers_lookup_failures(self) -> None:
        self._write_fake_xsession(exit_code=1, raw_stdout="boom")
        env = {"CLAUDE_CODE_SESSION_ID": "s1"}
        r1 = self._run("on", "goal", env_extra=env)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("mode: standby", r1.stdout)
        s1 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(s1["lookup_failures"]["codex:codex"]["count"], 1)

        # Second failure increments count to 2.
        r2 = self._run("status", "--refresh", env_extra=env)
        self.assertEqual(r2.returncode, 0)
        s2 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(s2["lookup_failures"]["codex:codex"]["count"], 2)

        # Recovery resets lookup_failures.
        self._write_fake_xsession(exit_code=0)
        r3 = self._run("status", "--refresh", env_extra=env)
        self.assertEqual(r3.returncode, 0)
        s3 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("codex:codex", s3["lookup_failures"])

    def test_concurrent_on_loses_no_session_and_off_all(self) -> None:
        procs = [
            subprocess.Popen(
                [sys.executable, str(XLOOP_BIN), "on", f"goal {i}", "--main", "claude-code", "--session-id", f"s{i}"],
                env=self._env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(6)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, f"stdout={out} stderr={err}")

        state = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        for i in range(6):
            key = f"claude-code:s{i}"
            self.assertIn(key, state["sessions"])
            self.assertEqual(state["sessions"][key]["goal"], f"goal {i}")

        # off --all removes all sessions without needing caller env vars.
        r_all = self._run("off", "--all")
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        state2 = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state2["sessions"], {})

    def test_corrupt_state_exits_1_and_is_not_overwritten(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        corrupt = "{not valid json"
        state_path = self.home / "state.json"
        state_path.write_text(corrupt, encoding="utf-8")

        for cmd in [
            ("status", "--main", "claude-code"),
            ("on", "g", "--main", "claude-code", "--session-id", "s1"),
            ("off", "--all"),
            ("clear", "all"),
        ]:
            r = self._run(*cmd)
            self.assertEqual(r.returncode, 1, f"expected 1 for {cmd}")
            self.assertEqual(state_path.read_text(encoding="utf-8"), corrupt)

    def test_format_quota_line_and_stale_marker(self) -> None:
        q = all_healthy_quota()
        q["codex"]["source"] = "/tmp/rollout-2026-12-25.jsonl"
        q["codex"]["updated_at"] = iso(NOW - timedelta(hours=2))
        q["codex"]["groups"][0]["windows"][0]["reset_passed"] = True
        q["antigravity"]["groups"] = [make_group("Gemini Models", 94.6, 61.6)]
        line = xloop.format_quota_line(make_state(q), "claude-code", NOW)
        self.assertIn("main 5h 80%/wk 8%", line)
        self.assertIn("codex 5h reset/wk 70% (stale 2h)", line)
        self.assertIn("agy-gemini 5h 94.6%/wk 61.6%", line)
        self.assertIn("agy-claude ?", line)

        # Live Codex source has no stale marker.
        q2 = all_healthy_quota()
        q2["codex"]["source"] = "codex app-server account/rateLimits/read"
        q2["codex"]["updated_at"] = iso(NOW - timedelta(minutes=2))
        line2 = xloop.format_quota_line(make_state(q2), "claude-code", NOW)
        self.assertNotIn("stale", line2)

    def test_session_config_overrides_and_latch_isolation(self) -> None:
        q = {
            "codex": {"groups": [make_group("Codex", 80, 80)]},
            "antigravity": {
                "groups": [
                    make_group("Gemini Models", 80, 80),
                    make_group("Claude and GPT models", 80, 80),
                ]
            },
            "claude-code": {"groups": [make_group("claude-code", 80, 62)]},
        }
        self._set_quota(q)
        env_a = {"CLAUDE_CODE_SESSION_ID": "sa"}
        env_b = {"CLAUDE_CODE_SESSION_ID": "sb"}
        self.assertEqual(self._run("on", "goal a", env_extra=env_a).returncode, 0)
        self.assertEqual(self._run("on", "goal b", env_extra=env_b).returncode, 0)
        calls = self._call_count()

        # Both sessions start in global config; override session A with weekly offload=70
        # and parallel=1/1 -> weekly 62% <= 70% immediately switches it to offload.
        r_cfg = self._run(
            "config",
            "--set",
            "main_offload_weekly_pct=70",
            "--set",
            "max_parallel_write=1",
            "--set",
            "max_parallel_readonly=1",
            env_extra=env_a,
        )
        self.assertEqual(r_cfg.returncode, 0, r_cfg.stderr)
        self.assertEqual(self._call_count(), calls)
        self.assertIn("main_offload_weekly_pct = 70 (session)", r_cfg.stdout)

        st_a = json.loads(self._run("status", "--json", env_extra=env_a).stdout)
        self.assertEqual(st_a["mode"], "offload")
        self.assertEqual(st_a["recommend"], "codex:gpt-6.3-astra")
        self.assertEqual(st_a["max_parallel"], {"write": 1, "readonly": 1})

        # Session B keeps the default threshold -> must stay active (not polluted by A's latch).
        st_b = json.loads(self._run("status", "--json", env_extra=env_b).stdout)
        self.assertEqual(st_b["mode"], "active")
        self.assertIsNone(st_b["recommend"])
        self.assertEqual(st_b["max_parallel"], {"write": 2, "readonly": 3})

        # Verify latches are scoped separately in state.json.
        raw_state = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertIn("claude-code:sa|claude-code:claude-code|weekly|main_offload", raw_state["latches"])
        self.assertNotIn("claude-code:sb|claude-code:claude-code|weekly|main_offload", raw_state["latches"])

        # Re-running `xloop on` keeps session A's overrides.
        self.assertEqual(self._run("on", "updated goal a", env_extra=env_a).returncode, 0)
        cfg_a = json.loads(self._run("config", "--json", env_extra=env_a).stdout)
        self.assertEqual(cfg_a["config"]["main_offload_weekly_pct"], 70)
        self.assertEqual(cfg_a["sources"]["main_offload_weekly_pct"], "session")

        # --unset falls back to global/default.
        self.assertEqual(self._run("config", "--unset", "main_offload_weekly_pct", env_extra=env_a).returncode, 0)
        self.assertEqual(self._run("clear", "main", env_extra=env_a).returncode, 0)
        st_a2 = json.loads(self._run("status", "--json", env_extra=env_a).stdout)
        self.assertEqual(st_a2["mode"], "active")

        # model_config: own limits per model, checked for unknown models and settings.
        lst = 'priority=["codex:gpt-6.3-astra", "claude-code:sonnet:built-in"]'
        for cfg, ok in [
            ('model_config={"claude-code:sonnet:built-in": {"worker_min_weekly_pct": 20}}', True),
            ('model_config={"claude-code:sonet:built-in": {"worker_min_weekly_pct": 20}}', False),
            ('model_config={"claude-code:haiku:built-in": {"worker_min_weekly_pct": 20}}', False),
            ('model_config={"claude-code:sonnet:built-in": {"worker_min_weekly_pc": 20}}', False),
            ('model_config={"claude-code:sonnet:built-in": {"worker_min_weekly_pct": 120}}', False),
            ('model_config={"claude-code:sonnet:built-in": 20}', False),
            ('model_config=[]', False),
            ('priority=["codex:gpt-6.3-astra", "self"]', False),
        ]:
            r_mc = self._run("config", "--set", lst, "--set", cfg, env_extra=env_a)
            self.assertEqual(r_mc.returncode, 0 if ok else 1, cfg + r_mc.stderr)
        saved = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["config"]["model_config"], {})
        self.assertEqual(
            saved["sessions"]["claude-code:sa"]["config"]["model_config"],
            {"claude-code:sonnet:built-in": {"worker_min_weekly_pct": 20}},
        )

        # Old setting names stop with a message and can be removed.
        saved["config"]["self_offload_weekly_pct"] = 60
        (self.home / "state.json").write_text(json.dumps(saved), encoding="utf-8")
        r_old = self._run("status", env_extra=env_b)
        self.assertEqual(r_old.returncode, 1)
        self.assertIn("main_offload_weekly_pct", r_old.stderr)
        self.assertEqual(self._run("config", "--global", "--unset", "self_offload_weekly_pct").returncode, 0)
        self.assertEqual(self._run("status", env_extra=env_b).returncode, 0)

        # Invalid key or value exits 1.
        self.assertEqual(self._run("config", "--set", "bogus=1", env_extra=env_a).returncode, 1)
        self.assertEqual(self._run("config", "--set", "main_offload_weekly_pct=150", env_extra=env_a).returncode, 1)
        self.assertEqual(self._run("config", "--set", "max_parallel_write=0", env_extra=env_a).returncode, 1)
        self.assertEqual(self._run("config", "--set", "max_parallel_write=true", env_extra=env_a).returncode, 1)
        self.assertEqual(self._run("config", "--set", 'priority=["antigravity"]', env_extra=env_a).returncode, 1)

        for bad in (
            "max_wait_hours=Infinity",
            "max_wait_hours=1e300",
            "max_wait_hours=NaN",
            "quota_cache_ttl_sec=Infinity",
            "backoff_min=[5, Infinity]",
        ):
            r_bad = self._run("config", "--set", bad, env_extra=env_a)
            self.assertEqual(r_bad.returncode, 1, bad)
            self.assertIn("at most 1000000", r_bad.stderr)

        # Global config update recomputes active sessions immediately.
        self.assertEqual(
            self._run("config", "--global", "--set", "max_parallel_readonly=4").returncode,
            0,
        )
        st_b2 = json.loads(self._run("status", "--json", env_extra=env_b).stdout)
        self.assertEqual(st_b2["max_parallel"], {"write": 2, "readonly": 4})

        # `xloop off` removes session A's config and scoped latches, leaving session B intact.
        self.assertEqual(self._run("off", env_extra=env_a).returncode, 0)
        raw_after = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("claude-code:sa", raw_after["sessions"])
        self.assertFalse(any(k.startswith("claude-code:sa|") for k in raw_after["latches"]))
        self.assertIn("claude-code:sb", raw_after["sessions"])

        # Setting config on an inactive session fails cleanly.
        self.assertEqual(self._run("config", "--set", "max_parallel_write=1", env_extra=env_a).returncode, 1)

    def test_pause_lasts_until_resume_or_on(self) -> None:
        env = {"CLAUDE_CODE_SESSION_ID": "s1"}

        def session() -> dict:
            return json.loads((self.home / "state.json").read_text(encoding="utf-8"))["sessions"]["claude-code:s1"]

        # Nothing to pause or resume yet.
        for cmd in ("pause", "resume"):
            r = self._run(cmd, env_extra=env)
            self.assertEqual(r.returncode, 1)
            self.assertIn("is not active", r.stderr)

        self._set_quota(all_healthy_quota())
        self.assertEqual(self._run("on", "goal a", env_extra=env).returncode, 0)
        self.assertEqual(self._run("config", "--set", "max_parallel_write=1", env_extra=env).returncode, 0)
        calls = self._call_count()
        r = self._run("pause", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mode: paused", r.stdout)
        self.assertIn("paused by the user", r.stdout)
        self.assertEqual(self._call_count(), calls)  # no quota lookup

        # Nothing but resume or on ends it, although helpers are free.
        for cmd in (
            ("status",),
            ("status", "--refresh"),
            ("config", "--set", "main_offload_5h_pct=20"),
            ("config", "--global", "--set", "worker_min_5h_pct=10"),
            ("cooldown", "codex", "--kind", "transient"),
            ("clear", "all"),
            ("status", "--refresh"),
        ):
            r = self._run(*cmd, env_extra=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            saved = session()
            self.assertEqual((saved["mode"], saved["reason"]), ("paused", "paused by the user"), cmd)
            self.assertEqual(saved["rule"], xloop.MODE_RULES["paused"])

        # Both ways out keep goal and settings.
        for cmd in ("resume", "on"):
            self.assertEqual(self._run("pause", env_extra=env).returncode, 0)
            r = self._run(cmd, env_extra=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            saved = session()
            self.assertEqual((saved["mode"], saved["goal"], saved["reason"]), ("offload", "goal a", None))
            self.assertEqual(saved["config"], {"max_parallel_write": 1, "main_offload_5h_pct": 20})

    def test_automatic_pause_waits_for_resume_and_pauses_again_if_still_blocked(self) -> None:
        env = {"CLAUDE_CODE_SESSION_ID": "s1"}
        self._set_quota(all_healthy_quota())
        self.assertEqual(self._run("on", "goal a", env_extra=env).returncode, 0)
        self.assertIn("mode: paused", self._run("cooldown", "main", "--kind", "auth", env_extra=env).stdout)
        r = self._run("resume", env_extra=env)
        self.assertIn("mode: paused", r.stdout)  # the login still fails
        self.assertIn("auth", r.stdout)
        self.assertEqual(self._run("clear", "main", env_extra=env).returncode, 0)
        self.assertIn("mode: paused", self._run("status", "--refresh", env_extra=env).stdout)
        self.assertIn("mode: offload", self._run("resume", env_extra=env).stdout)


class TestClaudeCodeHook(unittest.TestCase):
    """Tests for hooks/claude_code.py covering every branch and subprocess safety."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "xloop_home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_sessions(self, sessions: dict) -> None:
        (self.home / "state.json").write_text(
            json.dumps({"sessions": sessions}),
            encoding="utf-8",
        )

    def _invoke_in_process(self, stdin_text: str) -> tuple[int, dict]:
        with (
            mock.patch.dict(os.environ, {"XLOOP_HOME": str(self.home)}),
            mock.patch("sys.stdin", io.StringIO(stdin_text)),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            mock.patch("subprocess.Popen", side_effect=AssertionError("hook must not spawn subprocess")),
            mock.patch("subprocess.run", side_effect=AssertionError("hook must not spawn subprocess")),
        ):
            rc = hook.main()
            return rc, json.loads(out.getvalue())

    def test_hook_never_imports_subprocess(self) -> None:
        tree = ast.parse(HOOK_BIN.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".")[0], "subprocess")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual((node.module or "").split(".")[0], "subprocess")
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, ("system", "popen", "spawnl", "execv"))

    def test_absent_session_and_other_events_and_malformed_input(self) -> None:
        # Missing state.json -> {}.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "s1"})
        )
        self.assertEqual((rc, out), (0, {}))

        self._write_sessions({"claude-code:other": {"goal": "x", "mode": "active"}})
        # Absent session -> {}.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "s1"})
        )
        self.assertEqual((rc, out), (0, {}))

        # Other event -> {}.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "PreToolUse", "session_id": "other"})
        )
        self.assertEqual((rc, out), (0, {}))

        # Malformed stdin / non-dict -> {}, exit 0.
        for bad in ("", "{bad json", "[]", '"str"'):
            rc, out = self._invoke_in_process(bad)
            self.assertEqual((rc, out), (0, {}))

        # Corrupt state.json -> {}, exit 0.
        (self.home / "state.json").write_text("{broken", encoding="utf-8")
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "other"})
        )
        self.assertEqual((rc, out), (0, {}))

    def test_user_prompt_submit_active_and_standby(self) -> None:
        wake_iso = "2030-01-01T12:15:00Z"
        self._write_sessions(
            {
                "claude-code:s1": {
                    "goal": "build xloop",
                    "mode": "offload",
                    "recommend": "codex:gpt-6.3-astra",
                    "wake_at": None,
                    "reason": None,
                    "rule": xloop.MODE_RULES["offload"],
                },
                "claude-code:s2": {
                    "goal": "wait test",
                    "mode": "standby",
                    "recommend": None,
                    "wake_at": wake_iso,
                    "reason": "all blocked",
                    "rule": xloop.MODE_RULES["standby"],
                },
            }
        )

        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1"})
        )
        self.assertEqual(rc, 0)
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "UserPromptSubmit")
        ctx = hso["additionalContext"]
        self.assertNotIn("\n", ctx)
        self.assertIn("build xloop", ctx)
        self.assertIn("mode: offload", ctx)
        self.assertIn("codex:gpt-6.3-astra", ctx)
        self.assertIn("rule: allowed: plan", ctx)
        self.assertIn("run `~/.xloop/bin/xloop status` before handing out work; `~/.xloop/bin/xloop off` only when the user asks", ctx)

        rc2, out2 = self._invoke_in_process(
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s2"})
        )
        self.assertEqual(rc2, 0)
        ctx2 = out2["hookSpecificOutput"]["additionalContext"]
        self.assertIn("standby", ctx2)
        self.assertIn("cron:", ctx2)
        self.assertIn("rule: allowed: note progress, set the wake-up", ctx2)

    def test_paused_session_may_stop_and_is_not_told_to_go_on(self) -> None:
        self._write_sessions(
            {
                "claude-code:s1": {
                    "goal": "g",
                    "mode": "paused",
                    "reason": "paused by the user",
                    "rule": xloop.MODE_RULES["paused"],
                }
            }
        )
        _, out = self._invoke_in_process(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1"}))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("mode: paused | reason: paused by the user", ctx)
        self.assertIn("xloop resume` only when the user wants the loop to continue", ctx)
        self.assertNotIn("xloop status", ctx)
        _, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "s1", "background_tasks": [], "session_crons": []})
        )
        self.assertEqual(out, {})

    def test_standby_past_and_invalid_wake_at(self) -> None:
        past_iso = "2020-01-01T00:00:00Z"
        self._write_sessions(
            {
                "claude-code:past": {
                    "goal": "resume work",
                    "mode": "standby",
                    "recommend": None,
                    "wake_at": past_iso,
                    "rule": xloop.MODE_RULES["standby"],
                },
                "claude-code:nowake": {
                    "goal": "no wake",
                    "mode": "standby",
                    "recommend": None,
                    "wake_at": "invalid",
                },
            }
        )

        rc_u, out_u = self._invoke_in_process(
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "past"})
        )
        self.assertEqual(rc_u, 0)
        ctx_u = out_u["hookSpecificOutput"]["additionalContext"]
        self.assertIn("wake time reached: run `~/.xloop/bin/xloop status --refresh` now", ctx_u)
        self.assertNotIn("cron:", ctx_u)
        # The saved standby rule must not tell a woken session to sleep again.
        self.assertNotIn("set the wake-up", ctx_u)
        self.assertNotIn("rule:", ctx_u)

        rc_s, out_s = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "past"})
        )
        self.assertEqual(rc_s, 0)
        self.assertEqual(out_s["decision"], "block")
        self.assertEqual(
            out_s["reason"],
            "the wake time for goal 'resume work' has passed: run `~/.xloop/bin/xloop status --refresh` and follow it",
        )

        # Invalid/missing wake_at keeps present behaviour.
        rc_nu, out_nu = self._invoke_in_process(
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "nowake"})
        )
        self.assertEqual(rc_nu, 0)
        self.assertIn("recommend: none", out_nu["hookSpecificOutput"]["additionalContext"])

        rc_ns, out_ns = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "nowake"})
        )
        self.assertEqual(rc_ns, 0)
        self.assertEqual(out_ns["decision"], "block")
        self.assertIn("Run `~/.xloop/bin/xloop status` to get the wake time", out_ns["reason"])

    def test_stop_all_branches(self) -> None:
        wake_iso = "2030-01-01T12:15:00Z"
        self._write_sessions(
            {
                "claude-code:active": {"goal": "g1", "mode": "active", "recommend": None},
                "claude-code:offload": {
                    "goal": "g_off",
                    "mode": "offload",
                    "recommend": "codex:gpt-6.3-astra",
                    "rule": xloop.MODE_RULES["offload"],
                },
                "claude-code:standby": {"goal": "g2", "mode": "standby", "wake_at": wake_iso},
                "claude-code:paused": {"goal": "g3", "mode": "paused", "reason": "auth"},
            }
        )

        # Paused -> {}.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "paused"})
        )
        self.assertEqual((rc, out), (0, {}))

        # Non-empty background_tasks -> {} (both active and offload).
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "active", "background_tasks": [{"id": "t1"}]})
        )
        self.assertEqual((rc, out), (0, {}))
        rc_off_bg, out_off_bg = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "offload", "background_tasks": [{"id": "t1"}]})
        )
        self.assertEqual((rc_off_bg, out_off_bg), (0, {}))

        # Offload with empty lists -> block with offload rule.
        rc_off, out_off = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "offload", "background_tasks": []})
        )
        self.assertEqual(rc_off, 0)
        self.assertEqual(out_off["decision"], "block")
        self.assertIn("offload mode", out_off["reason"])
        self.assertIn("codex:gpt-6.3-astra", out_off["reason"])
        self.assertIn("forbidden:", out_off["reason"])

        # Non-empty session_crons -> {}.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "standby", "session_crons": [{"id": "c1"}]})
        )
        self.assertEqual((rc, out), (0, {}))

        # Active with empty lists -> block.
        rc, out = self._invoke_in_process(
            json.dumps(
                {
                    "hook_event_name": "Stop",
                    "session_id": "active",
                    "background_tasks": [],
                    "session_crons": [],
                }
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["decision"], "block")
        self.assertIn("g1", out["reason"])

        # Standby with empty lists -> block with wake time and cron.
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "standby"})
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["decision"], "block")
        self.assertIn("cron:", out["reason"])
        self.assertIn("one-shot", out["reason"])

        # Standby with a running worker but no wake-up -> still block; with a wake-up -> {}.
        base = {"hook_event_name": "Stop", "session_id": "standby", "background_tasks": [{"id": "t1"}]}
        rc, out = self._invoke_in_process(json.dumps({**base, "session_crons": []}))
        self.assertEqual(out["decision"], "block")
        self.assertIn("one-shot", out["reason"])
        rc, out = self._invoke_in_process(json.dumps({**base, "session_crons": [{"id": "c1"}]}))
        self.assertEqual((rc, out), (0, {}))
        # Claude Code versions that do not report wake-ups must not be blocked forever.
        rc, out = self._invoke_in_process(json.dumps(base))
        self.assertEqual((rc, out), (0, {}))

        # Standby with a free worker -> wake-up first, then hand out.
        self._write_sessions(
            {
                "claude-code:sbw": {
                    "goal": "g4", "mode": "standby", "wake_at": wake_iso, "recommend": "codex:gpt-6.3-astra",
                },
                "claude-code:active": {"goal": "g1", "mode": "active", "recommend": None},
            }
        )
        rc, out = self._invoke_in_process(
            json.dumps({"hook_event_name": "Stop", "session_id": "sbw", "background_tasks": [], "session_crons": []})
        )
        self.assertIn("then hand work to codex:gpt-6.3-astra (xsession)", out["reason"])
        rc, out = self._invoke_in_process(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "sbw"}))
        self.assertIn("recommend: codex:gpt-6.3-astra (xsession) | wake:", out["hookSpecificOutput"]["additionalContext"])

        # Built-in helper and active mode say what to do.
        self._write_sessions(
            {
                "claude-code:bi": {"goal": "g5", "mode": "offload", "recommend": "claude-code:sonnet:built-in"},
                "claude-code:active": {"goal": "g1", "mode": "active", "recommend": None},
            }
        )
        rc, out = self._invoke_in_process(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "bi"}))
        self.assertIn("claude-code:sonnet:built-in (built-in subagent)", out["hookSpecificOutput"]["additionalContext"])
        rc, out = self._invoke_in_process(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "active"}))
        self.assertIn("mode: active | work as normal", out["hookSpecificOutput"]["additionalContext"])

        # Smoke test executing hook script directly as a binary.
        proc = subprocess.run(
            [str(HOOK_BIN)],
            input=json.dumps({"hook_event_name": "Stop", "session_id": "active"}),
            env={"PATH": os.environ.get("PATH", ""), "XLOOP_HOME": str(self.home)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout)["decision"], "block")


if __name__ == "__main__":
    unittest.main()
