#!/usr/bin/env python3
"""Comprehensive unit, integration, and concurrency test suite for Antigravity Quota Pace."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import quota_tracker as qt

SCRIPT_PATH = str(SCRIPTS_DIR / "quota_tracker.py")


class QuotaTrackerCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = dt.datetime(2026, 12, 2, 12, 0, 0, tzinfo=dt.timezone.utc)
        self.reset_3h = qt._fmt_iso(self.now + dt.timedelta(hours=3))
        self.reset_expired = qt._fmt_iso(self.now - dt.timedelta(minutes=5))
        self.reset_5d = qt._fmt_iso(self.now + dt.timedelta(days=5))

    def test_v1_to_v2_migration_preserves_windows(self) -> None:
        v1 = {
            "week_started_utc": "2026-12-01T20:00:00Z",
            "max_windows_per_week": 4,
            "windows": [
                {
                    "index": 1,
                    "resets_at_utc": "2026-12-02T01:00:00Z",
                    "lowest_pct_seen": 21,
                    "latest_pct": 21,
                    "hit_limit": False,
                }
            ],
            "last_alert_key": "w1:old",
        }
        v2 = qt._migrate_state(v1, now=self.now)
        self.assertEqual(v2["schema_version"], 2)
        self.assertEqual(v2["weekly_budget_windows"], 4.0)
        self.assertEqual(len(v2["pools"]["gemini"]["windows"]), 1)
        self.assertEqual(v2["pools"]["gemini"]["windows"][0]["lowest_pct_seen"], 21.0)
        self.assertEqual(v2["week_started_utc"], "2026-12-01T20:00:00Z")

    def test_partial_windows_never_trigger_false_weekly_wind_down(self) -> None:
        st = qt._new_state(now=self.now - dt.timedelta(days=4), weekly_budget=4.0)
        for day_offset in range(4):
            t = self.now - dt.timedelta(days=3 - day_offset)
            rst = qt._fmt_iso(t + dt.timedelta(hours=5))
            qt.observe_quota(st, 99, rst, pool="gemini", now=t)

        burn = qt.compute_weekly_burn(st, pool="gemini", now=self.now)
        phase, _, _, _ = qt.classify_weekly_phase(st, pool="gemini", now=self.now)
        self.assertAlmostEqual(burn, 0.04, places=2)
        self.assertEqual(phase, "FULL_GRIND")
        key, msg = qt.build_transition_alert(st, pool="gemini", now=self.now)
        self.assertEqual((key, msg), ("", ""))

    def test_weighted_weekly_phase_transitions(self) -> None:
        st = qt._new_state(now=self.now - dt.timedelta(days=3), weekly_budget=4.0)
        # Window 1: burned 0.80, Window 2: burned 0.80, Window 3: burned 0.50 => 2.10 / 4.0 => PACE_DOWN
        t1 = self.now - dt.timedelta(days=2)
        t2 = self.now - dt.timedelta(days=1)
        qt.observe_quota(st, 20, qt._fmt_iso(t1 + dt.timedelta(hours=4)), pool="gemini", now=t1)
        qt.observe_quota(st, 20, qt._fmt_iso(t2 + dt.timedelta(hours=4)), pool="gemini", now=t2)
        qt.observe_quota(st, 50, self.reset_3h, pool="gemini", now=self.now)

        phase, burn, _, _ = qt.classify_weekly_phase(st, pool="gemini", now=self.now)
        self.assertAlmostEqual(burn, 2.10, places=2)
        self.assertEqual(phase, "PACE_DOWN_CONSOLIDATE")
        key, msg = qt.build_transition_alert(st, pool="gemini", now=self.now)
        self.assertIn("PACE-DOWN", msg)
        self.assertTrue(key.endswith(":phase_pace_down"))

        # Burn another 1.0 in window 4 -> 3.10 / 4.0 => FINAL_WEEKLY_WIND_DOWN
        t4 = self.now + dt.timedelta(hours=6)
        qt.observe_quota(st, 0, qt._fmt_iso(t4 - dt.timedelta(hours=1)), pool="gemini", now=t4 - dt.timedelta(hours=2))
        qt.observe_quota(st, 60, qt._fmt_iso(t4 + dt.timedelta(hours=4)), pool="gemini", now=t4)
        phase4, burn4, _, _ = qt.classify_weekly_phase(st, pool="gemini", now=t4)
        self.assertGreaterEqual(burn4, 3.0)
        self.assertEqual(phase4, "FINAL_WEEKLY_WIND_DOWN")

    def test_rolling_7d_pruning_drops_old_windows(self) -> None:
        st = qt._new_state(now=self.now - dt.timedelta(days=10), weekly_budget=4.0)
        old_t = self.now - dt.timedelta(days=8)
        qt.observe_quota(st, 10, qt._fmt_iso(old_t + dt.timedelta(hours=2)), pool="gemini", now=old_t)
        qt.observe_quota(st, 70, self.reset_3h, pool="gemini", now=self.now)
        self.assertEqual(len(st["pools"]["gemini"]["windows"]), 1)
        self.assertAlmostEqual(qt.compute_weekly_burn(st, pool="gemini", now=self.now), 0.30, places=2)

    def test_multi_pool_isolation_gemini_and_claude(self) -> None:
        st = qt._new_state(now=self.now, weekly_budget=4.0)
        qt.observe_quota(st, 18, self.reset_3h, pool="gemini", now=self.now)
        qt.observe_quota(st, 92, qt._fmt_iso(self.now + dt.timedelta(hours=4)), pool="claude", now=self.now)
        self.assertEqual(len(st["pools"]["gemini"]["windows"]), 1)
        self.assertEqual(len(st["pools"]["claude"]["windows"]), 1)
        self.assertAlmostEqual(qt.compute_weekly_burn(st, pool="gemini", now=self.now), 0.82, places=2)
        self.assertAlmostEqual(qt.compute_weekly_burn(st, pool="claude", now=self.now), 0.08, places=2)

        deny_g, _ = qt._should_block_spawn(st, pool="gemini", now=self.now)
        deny_c, _ = qt._should_block_spawn(st, pool="claude", now=self.now)
        self.assertTrue(deny_g)
        self.assertFalse(deny_c)

    def test_weekly_cap_over_6h_not_misclassified_as_5h_window(self) -> None:
        st = qt._new_state(now=self.now, weekly_budget=4.0)
        qt.observe_quota(st, 4, self.reset_5d, pool="gemini", now=self.now)
        self.assertEqual(len(st["pools"]["gemini"]["windows"]), 0)
        self.assertIsNotNone(st["pools"]["gemini"]["weekly_cap"])
        self.assertEqual(len(st["pools"]["gemini"]["observed_weekly_caps"]), 1)

        key, msg = qt.build_transition_alert(st, pool="gemini", now=self.now)
        self.assertIn("QUOTA WEEKLY CAP", msg)
        self.assertIn("do NOT arm a multi-day one-shot timer", msg)
        self.assertTrue(key.startswith("gemini:weeklycap:"))

    def test_expired_window_does_not_alert_or_block_spawn(self) -> None:
        st = qt._new_state(now=self.now - dt.timedelta(hours=2), weekly_budget=4.0)
        qt.observe_quota(st, 12, self.reset_expired, pool="gemini", now=self.now - dt.timedelta(minutes=30))
        key, msg = qt.build_transition_alert(st, pool="gemini", now=self.now)
        self.assertEqual((key, msg), ("", ""))
        deny, _ = qt._should_block_spawn(st, pool="gemini", now=self.now)
        self.assertFalse(deny)

    def test_burn_rate_eta_calculation(self) -> None:
        st = qt._new_state(now=self.now - dt.timedelta(hours=1), weekly_budget=4.0)
        qt.observe_quota(st, 80, self.reset_3h, pool="gemini", now=self.now - dt.timedelta(hours=1))
        qt.observe_quota(st, 50, self.reset_3h, pool="gemini", now=self.now)
        win = st["pools"]["gemini"]["windows"][-1]
        rate, mins_soft = qt.compute_burn_rate(win, soft_land_pct=20)
        self.assertAlmostEqual(rate or 0.0, 30.0, places=1)
        self.assertAlmostEqual(mins_soft or 0.0, 60.0, places=1)

    def test_v1_migration_handles_null_fields(self) -> None:
        v1: dict[str, Any] = {
            "week_started_utc": "2026-12-01T20:00:00Z",
            "max_windows_per_week": None,
            "windows": [
                {
                    "index": 1,
                    "resets_at_utc": "2026-12-02T01:00:00Z",
                    "lowest_pct_seen": None,
                    "latest_pct": 44,
                    "first_pct_seen": None,
                },
                {
                    "index": 2,
                    "resets_at_utc": "2026-12-02T06:00:00Z",
                    "lowest_pct_seen": None,
                    "latest_pct": None,
                },
            ],
        }
        v2 = qt._migrate_state(v1, now=self.now)
        self.assertEqual(v2["weekly_budget_windows"], qt.DEFAULT_WEEKLY_BUDGET)
        wins = v2["pools"]["gemini"]["windows"]
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0]["lowest_pct_seen"], 44.0)
        self.assertEqual(wins[0]["first_pct_seen"], 44.0)
        self.assertEqual(wins[1]["lowest_pct_seen"], 100.0)

    def test_per_conversation_alert_deduplication(self) -> None:
        st = qt._new_state(now=self.now)
        self.assertTrue(qt._record_alert_sent(st, "worker-1", "gemini:w1:low20"))
        self.assertFalse(qt._record_alert_sent(st, "worker-1", "gemini:w1:low20"))
        # Coordinator must STILL receive the alert even after worker-1 saw it!
        self.assertTrue(qt._record_alert_sent(st, "coordinator-1", "gemini:w1:low20"))
        self.assertFalse(qt._record_alert_sent(st, "coordinator-1", "gemini:w1:low20"))


class TranscriptParsingTests(unittest.TestCase):
    def test_chronological_order_and_false_positive_immunity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "transcript.jsonl"
            full = Path(td) / "transcript_full.jsonl"
            lines = [
                # Step 0: User pastes a fake quota alert in prompt -> MUST BE IGNORED
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "content": (
                        "[quota] model gemini-4-neon is low on quota "
                        "(5% remaining, resets at 2026-12-02T15:00:00Z)"
                    ),
                },
                # Step 1: Planner writes code/docs containing fake quota -> MUST BE IGNORED
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "content": '{"gemini-4-neon": {"quota_remaining": "9%", "quota_resets": "2026-12-02T15:00:00Z"}}',
                },
                # Step 2: read_file output containing docs/tests -> MUST BE IGNORED
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "content": (
                        "Showing lines 1-20 of 20\n"
                        "1: [quota] model gemini-4-neon is low on quota "
                        "(3% remaining, resets at 2026-12-02T15:00:00Z)"
                    ),
                },
                # Step 3: Genuine swarm(action="models") snapshot with 2 gemini models (80% & 45%) + 1 claude (90%)
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "content": json.dumps(
                        {
                            "gemini-4-hydrogen": {
                                "quota_remaining": "80%",
                                "quota_resets": "2026-12-02T15:00:00Z",
                            },
                            "gemini-4-neon": {
                                "quota_resets": "2026-12-02T15:00:00Z",
                                "quota_remaining": "45%",
                            },
                            "Claude Opus 5.5 (thinking)": {
                                "quota_remaining": "90%",
                                "quota_resets": "2026-12-02T16:30:00Z",
                            },
                        }
                    ),
                },
                # Step 4: Later genuine system low-quota notice at 18%
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "content": (
                        "[quota] model Gemini 4 Neon (High) is low on quota "
                        "(18% remaining, resets at 2026-12-02T15:00:00Z)"
                    ),
                },
                # Step 5: Truncated record in compact transcript -> resolved via transcript_full.jsonl
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "content": "...truncated...",
                    "truncated_fields": ["content"],
                },
            ]
            tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            full_line = {
                "step_index": 5,
                "type": "GENERIC",
                "content": (
                    "[quota] model gemini-4-neon is low on quota "
                    "(15% remaining, resets at 2026-12-02T15:00:00Z)"
                ),
            }
            full.write_text(json.dumps(full_line) + "\n", encoding="utf-8")

            obs = qt.scan_transcript_for_quota(tr)
            # Expect: step 3 gemini min=45%, step 3 claude=90%, step 4 gemini=18%, step 5 gemini=15%
            self.assertEqual(
                obs,
                [
                    ("gemini", 45.0, "2026-12-02T15:00:00Z"),
                    ("claude", 90.0, "2026-12-02T16:30:00Z"),
                    ("gemini", 18.0, "2026-12-02T15:00:00Z"),
                    ("gemini", 15.0, "2026-12-02T15:00:00Z"),
                ],
            )


class HookAndCliIntegrationTests(unittest.TestCase):
    def _run(
        self,
        args: list[str],
        *,
        stdin_obj: dict[str, Any] | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, SCRIPT_PATH, *args],
            input=json.dumps(stdin_obj) if stdin_obj is not None else None,
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )

    def test_all_four_hooks_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            tr = Path(td) / "transcript.jsonl"
            future_reset = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2))

            # 1. SessionStart emits 0-token user_markdown banner
            p_ss = self._run(
                ["--state-file", str(st), "--hook-session-start"],
                stdin_obj={"cwd": td, "conversationId": "c1", "modelName": "Gemini 4 Neon (High)"},
            )
            ss_out = json.loads(p_ss.stdout)
            step = ss_out["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")
            self.assertIn("Antigravity Quota Pace", step["metadata"]["user_markdown"])

            # 2. PreInvocation detects <=20% and alerts BOTH worker and coordinator independently
            tr.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": (
                            "[quota] model gemini-4-neon is low on quota "
                            f"(17% remaining, resets at {future_reset})"
                        ),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            p_w = self._run(
                ["--state-file", str(st), "--hook-pre-invocation"],
                stdin_obj={"cwd": td, "conversationId": "worker-conv", "transcriptPath": str(tr)},
            )
            w_msg = json.loads(p_w.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("QUOTA SOFT-LANDING GUARD", w_msg)

            p_c = self._run(
                ["--state-file", str(st), "--hook-pre-invocation"],
                stdin_obj={"cwd": td, "conversationId": "coord-conv", "transcriptPath": str(tr)},
            )
            c_msg = json.loads(p_c.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("QUOTA SOFT-LANDING GUARD", c_msg)

            # Repeated call on same coordinator conversation emits {}
            p_c2 = self._run(
                ["--state-file", str(st), "--hook-pre-invocation"],
                stdin_obj={"cwd": td, "conversationId": "coord-conv", "transcriptPath": str(tr)},
            )
            self.assertEqual(json.loads(p_c2.stdout), {})

            # 3. PreToolUse denies swarm(action="add") and invoke_subagent, allows swarm(action="status") & schedule
            p_deny = self._run(
                ["--state-file", str(st), "--hook-pre-tool-use"],
                stdin_obj={"cwd": td, "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}}},
            )
            self.assertEqual(json.loads(p_deny.stdout)["decision"], "deny")

            p_deny_sub = self._run(
                ["--state-file", str(st), "--hook-pre-tool-use"],
                stdin_obj={"cwd": td, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research"}}},
            )
            self.assertEqual(json.loads(p_deny_sub.stdout)["decision"], "deny")

            p_allow_status = self._run(
                ["--state-file", str(st), "--hook-pre-tool-use"],
                stdin_obj={"cwd": td, "toolCall": {"name": "swarm", "args": {"action": "status"}}},
            )
            self.assertEqual(json.loads(p_allow_status.stdout)["decision"], "allow")

            p_allow_override = self._run(
                ["--state-file", str(st), "--hook-pre-tool-use"],
                stdin_obj={"cwd": td, "toolCall": {"name": "swarm", "args": {"action": "add"}}},
                env_extra={"AGY_PACE_GATE_SWARM": "0"},
            )
            self.assertEqual(json.loads(p_allow_override.stdout)["decision"], "allow")

            # 4. Stop hook records 429 hit automatically
            p_stop = self._run(
                ["--state-file", str(st), "--hook-stop"],
                stdin_obj={"cwd": td, "terminationReason": "ERROR", "error": "HTTP 429 RESOURCE_EXHAUSTED"},
            )
            self.assertEqual(json.loads(p_stop.stdout), {})
            final = qt.load_state(st)
            self.assertTrue(final["pools"]["gemini"]["windows"][-1]["hit_limit"])
            self.assertEqual(final["pools"]["gemini"]["windows"][-1]["latest_pct"], 0.0)

    def test_cli_statusline_ground_truth_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            reset_6d = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=6))
            payload = {
                "model": {"id": "Gemini 4 Neon (High)"},
                "quota": {
                    "gemini-weekly": {
                        "remaining_fraction": 0.724,
                        "reset_time": reset_6d,
                        "reset_in_seconds": 518400,
                    }
                },
            }
            p = self._run(["--state-file", str(st), "--statusline"], stdin_obj=payload)
            self.assertIn("Wk 72.4%", p.stdout)
            saved = qt.load_state(st)
            self.assertAlmostEqual(saved["pools"]["gemini"]["weekly_cap"]["remaining_pct"], 72.4, places=1)
            self.assertEqual(saved["pools"]["gemini"]["weekly_cap"]["source"], "statusline")

    def test_scope_dir_filters_out_of_scope_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            allowed = Path(td) / "allowed"
            other = Path(td) / "other"
            allowed.mkdir()
            other.mkdir()
            p = self._run(
                ["--state-file", str(st), "--scope-dir", str(allowed), "--hook-session-start"],
                stdin_obj={"cwd": str(other)},
            )
            self.assertEqual(json.loads(p.stdout), {})

    def test_cli_subcommands_status_doctor_simulate_benchmark(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            future_reset = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3))
            self._run(["--state-file", str(st), "record", "--pct", "62", "--resets", future_reset])
            p_json = self._run(["--state-file", str(st), "status", "--json"])
            data = json.loads(p_json.stdout)
            self.assertEqual(data["pool"], "gemini")
            self.assertAlmostEqual(data["weekly_burn_eq"], 0.38, places=2)

            p_doc = self._run(["--state-file", str(st), "doctor"])
            self.assertIn("Result: HEALTHY", p_doc.stdout)

            p_sim = self._run(["simulate"])
            self.assertIn("429 coordinator crashes", p_sim.stdout)

            p_bench = self._run(["benchmark", "--workers", "12", "--runs", "5"])
            self.assertIn("failures=0", p_bench.stdout)

            self._run(["--state-file", str(st), "reset-week", "--budget", "6.0"])
            after_rst = qt.load_state(st)
            self.assertEqual(after_rst["weekly_budget_windows"], 6.0)
            self.assertEqual(after_rst["pools"]["gemini"]["windows"], [])

    def test_pre_tool_use_catches_mid_turn_transcript_drop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            tr = Path(td) / "transcript.jsonl"
            future_reset = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2))
            # Start of turn was 30% (allowed)
            self._run(["--state-file", str(st), "record", "--pct", "30", "--resets", future_reset])
            # Mid-turn swarm(models) in transcript drops to 16% before next PreInvocation
            tr.write_text(
                json.dumps(
                    {
                        "step_index": 7,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "models": {
                                    "gemini-4-neon": {
                                        "metadata": {"tier": "pro"},
                                        "quota_remaining": "16%",
                                        "quota_resets": future_reset,
                                    }
                                }
                            }
                        ),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            p_deny = self._run(
                ["--state-file", str(st), "--hook-pre-tool-use"],
                stdin_obj={
                    "cwd": td,
                    "transcriptPath": str(tr),
                    "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w2"}},
                },
            )
            self.assertEqual(json.loads(p_deny.stdout)["decision"], "deny")

    def test_bouncing_quota_never_refires_same_alert_key(self) -> None:
        st = qt._new_state(now=dt.datetime(2026, 12, 2, 12, 0, 0, tzinfo=dt.timezone.utc))
        self.assertTrue(qt._record_alert_sent(st, "coord", "gemini:w3:phase_pace_down"))
        self.assertTrue(qt._record_alert_sent(st, "coord", "gemini:w3:low20"))
        # Bouncing back above 20% must NOT re-emit phase_pace_down for the same conversation & window
        self.assertFalse(qt._record_alert_sent(st, "coord", "gemini:w3:phase_pace_down"))

    def test_malformed_env_soft_land_pct_fails_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            p1 = self._run(
                ["--state-file", str(st), "--hook-pre-invocation"],
                stdin_obj={"cwd": td},
                env_extra={"AGY_PACE_SOFT_LAND_PCT": "not-a-number"},
            )
            self.assertEqual(json.loads(p1.stdout), {})
            p2 = self._run(
                ["--state-file", str(st), "--hook-pre-invocation"],
                stdin_obj={"cwd": td},
                env_extra={"AGY_PACE_SOFT_LAND_PCT": "25%"},
            )
            self.assertEqual(json.loads(p2.stdout), {})

    def test_invalid_cli_record_timestamp_returns_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            proc = subprocess.run(
                [sys.executable, SCRIPT_PATH, "--state-file", str(st), "record", "--pct", "50", "--resets", "bad-ts"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("invalid ISO-8601", proc.stderr)

    def test_pre_tool_use_gate_parking_tools_and_weekly_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            reset_2h = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2))
            self._run(["--state-file", str(st), "record", "--pct", "15", "--resets", reset_2h])

            # Parking and observation tools must stay allowed even at <=20%.
            allowed_calls = [
                {"name": "swarm", "args": {"action": "status"}},
                {"name": "swarm", "args": {"action": "models"}},
                {"name": "swarm", "args": {"action": "kill", "name": "w1"}},
                {"name": "schedule", "args": {"DurationSeconds": 7290, "Prompt": "Resume"}},
                {"name": "write_file", "args": {"Path": "HANDOFF.md"}},
            ]
            for tool_call in allowed_calls:
                proc = self._run(
                    ["--state-file", str(st), "--hook-pre-tool-use"],
                    stdin_obj={"cwd": td, "toolCall": tool_call},
                )
                self.assertEqual(json.loads(proc.stdout)["decision"], "allow", msg=str(tool_call))

            # Spawning tools are denied unless AGY_PACE_GATE_SWARM=0.
            for spawn_call in (
                {"name": "swarm", "args": {"action": "add", "name": "w2"}},
                {"name": "invoke_subagent", "args": {"TypeName": "research"}},
            ):
                p_deny = self._run(
                    ["--state-file", str(st), "--hook-pre-tool-use"],
                    stdin_obj={"cwd": td, "toolCall": spawn_call},
                )
                deny_json = json.loads(p_deny.stdout)
                self.assertEqual(deny_json["decision"], "deny")
                self.assertIn("safety brake", deny_json["reason"])

                p_override = self._run(
                    ["--state-file", str(st), "--hook-pre-tool-use"],
                    stdin_obj={"cwd": td, "toolCall": spawn_call},
                    env_extra={"AGY_PACE_GATE_SWARM": "0"},
                )
                self.assertEqual(json.loads(p_override.stdout)["decision"], "allow")

            # Weekly-cap lockout (>6h reset at <=20%) also blocks spawns cleanly.
            st_weekly = Path(td) / "weekly_state.json"
            reset_5d = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5))
            self._run(["--state-file", str(st_weekly), "record", "--pct", "8", "--resets", reset_5d])
            p_wk_deny = self._run(
                ["--state-file", str(st_weekly), "--hook-pre-tool-use"],
                stdin_obj={"cwd": td, "toolCall": {"name": "swarm", "args": {"action": "add"}}},
            )
            wk_json = json.loads(p_wk_deny.stdout)
            self.assertEqual(wk_json["decision"], "deny")
            self.assertIn("weekly pool", wk_json["reason"])

    def test_simulate_benchmark_and_status_all_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            reset_3h = qt._fmt_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3))
            self._run(["--state-file", str(st), "record", "--pct", "65", "--resets", reset_3h, "--pool", "gemini"])
            self._run(["--state-file", str(st), "record", "--pct", "90", "--resets", reset_3h, "--pool", "claude"])

            p_all = self._run(["--state-file", str(st), "status", "--pool", "all", "--json"])
            all_data = json.loads(p_all.stdout)
            self.assertIn("gemini", all_data)
            self.assertIn("claude", all_data)
            self.assertAlmostEqual(all_data["gemini"]["weekly_burn_eq"], 0.35, places=2)
            self.assertAlmostEqual(all_data["claude"]["weekly_burn_eq"], 0.10, places=2)

            p_sim = self._run(["simulate", "--json"])
            sim_data = json.loads(p_sim.stdout)
            self.assertEqual(sim_data["metrics"]["unpaced_429_crashes"], 4)
            self.assertEqual(sim_data["metrics"]["paced_429_crashes"], 0)
            self.assertEqual(sim_data["metrics"]["paced_soft_landings"], 4)
            self.assertEqual(sim_data["metrics"]["paced_blocked_spawns"], 4)
            self.assertAlmostEqual(sim_data["metrics"]["paced_final_burn_eq"], 3.32, places=2)
            self.assertEqual(len(sim_data["sessions"]), 6)

            p_bench = self._run(["benchmark", "--workers", "12", "--runs", "5", "--json"])
            bench_data = json.loads(p_bench.stdout)
            self.assertTrue(bench_data["integrity_ok"])
            self.assertEqual(bench_data["failures"], 0)
            self.assertEqual(bench_data["workers"], 12)
            self.assertEqual(bench_data["actual_min_pct"], bench_data["expected_min_pct"])
            self.assertEqual(len(bench_data["latencies_ms"]), 5)


class PluginManifestSchemaTests(unittest.TestCase):
    def test_plugin_json_matches_official_v1_schema(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed_keys = {
            "$schema", "name", "displayName", "display_name", "description", "version",
            "disabled", "logo", "suggestedPrompts", "suggested_prompts", "skills",
            "author", "homepage", "repository", "license", "keywords", "extensions",
        }
        self.assertTrue(set(manifest.keys()).issubset(allowed_keys))
        self.assertIsInstance(manifest["name"], str)
        self.assertEqual(manifest["version"], qt.__version__)
        self.assertIsInstance(manifest["repository"], str)
        self.assertIsInstance(manifest["homepage"], str)
        self.assertIsInstance(manifest["license"], str)
        self.assertLessEqual(len(manifest.get("suggestedPrompts", [])), 3)
        self.assertTrue((ROOT / manifest["logo"]).is_file())
        self.assertTrue((ROOT / "rules" / "AGENTS.md").is_file())
        self.assertTrue((ROOT / "skills" / "quota-pace" / "SKILL.md").is_file())

    def test_hooks_json_and_standalone_manifest_path_integrity(self) -> None:
        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        standalone = json.loads((ROOT / "examples" / "hooks.standalone.json").read_text(encoding="utf-8"))
        valid_flags = {
            "--hook-session-start",
            "--hook-pre-invocation",
            "--hook-pre-tool-use",
            "--hook-stop",
        }

        for manifest_name, doc in (("hooks.json", hooks), ("hooks.standalone.json", standalone)):
            cfg = doc["antigravity-quota-pace"]
            self.assertTrue(cfg["enabled"], msg=manifest_name)
            for event in ("SessionStart", "PreInvocation", "PreToolUse", "Stop"):
                self.assertIn(event, cfg, msg=f"{manifest_name}:{event}")
                entries = cfg[event]
                self.assertIsInstance(entries, list)
                hook_items = entries[0]["hooks"] if event == "PreToolUse" else entries
                if event == "PreToolUse":
                    self.assertIn("matcher", entries[0])
                    self.assertIn("swarm", entries[0]["matcher"])
                    self.assertIn("invoke_subagent", entries[0]["matcher"])
                for item in hook_items:
                    cmd_parts = item["command"].split()
                    self.assertEqual(cmd_parts[0], "python3")
                    self.assertIn(cmd_parts[-1], valid_flags)
                    if manifest_name == "hooks.json":
                        rel_script = cmd_parts[1]
                        self.assertTrue((ROOT / rel_script).is_file(), msg=f"Missing {rel_script}")
                    else:
                        self.assertTrue(cmd_parts[1].endswith("quota_tracker.py"))

        skill_md = (ROOT / "skills" / "quota-pace" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill_md.startswith("---\nname: quota-pace\n"))

    def test_repo_zero_em_dash_and_zero_pii_hygiene(self) -> None:
        em_dash = "\u2014"
        forbidden_paths = (
            "/" + "Users/",
            "C:\\" + "Users\\",
            "/home/" + "aman",
            "@" + "gmail.com",
        )
        scan_files: list[Path] = []
        for rel in (
            "README.md",
            "plugin.json",
            "hooks.json",
            "pyproject.toml",
            "rules/AGENTS.md",
            "skills/quota-pace/SKILL.md",
            "examples/hooks.standalone.json",
            ".github/workflows/ci.yml",
        ):
            p = ROOT / rel
            if p.is_file():
                scan_files.append(p)
        for folder in ("scripts", "tests", "tools", "docs"):
            d = ROOT / folder
            if d.is_dir():
                for p in sorted(d.rglob("*")):
                    if p.is_file() and p.suffix in {".py", ".md", ".json", ".yml", ".yaml", ".toml"}:
                        scan_files.append(p)

        for path in scan_files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count(em_dash), 0, msg=f"Em dash found in {path.relative_to(ROOT)}")
            for marker in forbidden_paths:
                self.assertEqual(
                    text.count(marker),
                    0,
                    msg=f"PII/local path {marker!r} found in {path.relative_to(ROOT)}",
                )


if __name__ == "__main__":
    unittest.main()
