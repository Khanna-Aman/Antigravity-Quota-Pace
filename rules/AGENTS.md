# Antigravity Quota Pace — Autonomous Pacing & Soft-Landing Rules

These guidelines keep long-running autonomous `/goal` and `/swarm` sessions from hitting `429` wakeup freezes or exhausting a rolling weekly quota cap mid-experiment.

## 1. Concurrency & External Compute Discipline
- **Cap concurrent `/swarm` workers to `<= 2`** so a single parallel wave cannot drain the final `20%` of a 5-hour quota pool before the coordinator gets a turn to park.
- **Let zero-token external compute work while you sleep:** Launch long local or remote training, evaluation, build, or transfer jobs (`nohup`, `tmux`, cluster schedulers) *before* parking so compute runs at `0` LLM tokens during the 5-hour reset wait.

## 2. Soft-Landing Protocol (`<= 20%` Remaining in a 5-Hour Window)
The `PreToolUse` safety brake automatically blocks spawning new `swarm(action="add")` workers or `invoke_subagent` calls once the active pool reaches `<= 20%` (`AGY_PACE_GATE_SWARM=0` disables it). Status, kill, file-write, and `schedule` tools remain allowed so you can land cleanly:
1. **Stop dispatching new workers immediately** upon seeing a `QUOTA SOFT-LANDING GUARD` alert (or `<= 20%` in `swarm(action="models")`).
2. Let any fast in-flight step finish and update `HANDOFF.md` (or your project's state file) with exact resume instructions.
3. **Pause recurring heartbeat crons** (e.g., `17,47 * * * *`) while resting so idle ticks never drain the remaining `20%` safety cushion into a `429`.
4. If a `/swarm` stall `monitor` is active, post a concise `[done] ...` status (with no `@mention`) so it stays silent during the intentional rest.
5. **Arm a single one-shot wakeup timer:** `schedule(DurationSeconds=secs_to_reset + 90, Prompt=...)` instructing the agent to re-arm the heartbeat cron on wakeup and resume from `HANDOFF.md`.
6. **End your turn cleanly in IDLE above `0%`** — never let the coordinator hit `429`, because an errored turn can freeze queued scheduled wakeups until a human intervenes.

## 3. Weekly Rolling-7d Pacing (Default: `4.0` Window-Equivalents)
- **`FULL_GRIND` (`< 50%` weekly burn):** Normal exploration and parallel execution (`<= 2` concurrent workers).
- **`PACE_DOWN_CONSOLIDATE` (`50%–75%` weekly burn):** Stop opening speculative tracks; verify, consolidate, and bank best results.
- **`FINAL_WEEKLY_WIND_DOWN` (`>= 75%` weekly burn):** Freeze new heavy experiments, verify zero orphan remote/background jobs, update `HANDOFF.md`, and stop cleanly above `20%`.
- **`QUOTA WEEKLY CAP` (`> 6h` reset detected):** Do **not** arm a multi-day one-shot timer. Cancel recurring daemon schedules, finalize `HANDOFF.md`, and stop cleanly.
- Run `python3 scripts/quota_tracker.py reset-week` (or invoke `/quota-pace`) whenever a fresh weekly quota cycle starts.
