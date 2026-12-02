<p align="center">
  <img src="assets/logo.svg" alt="Antigravity Quota Pace logo" width="84" height="84">
</p>

<h1 align="center">Antigravity Quota Pace</h1>

<p align="center">
  <a href="https://github.com/Khanna-Aman/Antigravity-Quota-Pace/actions/workflows/ci.yml"><img src="https://github.com/Khanna-Aman/Antigravity-Quota-Pace/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue.svg" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/surfaces-App%20%7C%20CLI%20%7C%20IDE-purple.svg" alt="Antigravity Surfaces">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-yellow.svg" alt="MIT License"></a>
</p>

**A zero-dependency, native Google Antigravity Plugin (App, CLI & IDE) that prevents long-running autonomous `/goal` and `/swarm` sessions from crashing into `429` wakeup freezes or silently burning through rolling weekly quotas.**

```text
$ python3 scripts/quota_tracker.py status
Antigravity Quota Pace [gemini]: [#####-----] `1.99/4.00 wk-eq` (`FULL_GRIND`) | 5h `65%` (resets `2026-12-02T11:21:30Z` in 2h 36m)
```

> Built and battle-tested on **Google AI Pro** for heavy multi-window autonomous runs, with weighted rolling-7d burn and a configurable weekly budget (`--budget`) so **Google AI Ultra** and lighter workflows work cleanly with zero false alarms.

---

## The Problem It Solves

Long-running autonomous Antigravity sessions operate inside a rolling **5-hour quota window** nested under a **rolling weekly quota cap**. Without explicit pacing, four predictable failure modes derail unattended runs:

1. **Coordinator `429` wakeup freeze:** If the coordinator hits `0%` (`HTTP 429`) mid-turn, the turn ends in an error state and queued `schedule` timers/crons stop waking the conversation until a human manually intervenes.
2. **Parallel `/swarm` overshoot:** Spawning 3+ concurrent workers can drain the final `20%` of a 5-hour window in a single wave before the coordinator gets a turn to park.
3. **Heartbeat cron drain during rest:** Leaving a recurring cron (e.g. `:17/:47`) firing during a 3–4 hour reset wait silently burns the remaining `20%` cushion into a `429`.
4. **Silent weekly exhaustion:** Without rolling weekly visibility, an autonomous run can enter the final stretch of its weekly cap mid-experiment, leaving orphan remote jobs or incomplete handoffs.

---

## Architecture

`Antigravity Quota Pace` hooks into **all 4 official Antigravity lifecycle events** (`hooks.json`) with `<30ms` cold latency, cross-platform file locking (`fcntl` / `msvcrt`), atomic temp-file swaps, and **zero external Python dependencies**:

```mermaid
flowchart LR
    SS["SessionStart Hook"] -->|"0-token UI banner (user_markdown)"| UI["Chat / IDE / CLI UI"]
    PI["PreInvocation Hook"] -->|"Chronological JSONL scan (<30ms)"| ST[("File-Locked State\nquota_tracker.json\n(Multi-Pool + Rolling 7d)")]
    SL["CLI statusLine (--statusline)"] -->|"Ground-truth weekly JSON"| ST
    ST -->|"Per-conversation transition alert"| PI
    PT["PreToolUse Hook\n(swarm / invoke_subagent)"] -->|"Check <= 20% active pool"| ST
    PT -->|"<= 20%: DENY spawn\n(status/kill/write/schedule ALLOWED)"| PARK["Clean Soft-Landing\n1. Update HANDOFF.md\n2. Pause heartbeat cron\n3. schedule(reset + 90s)\n4. Exit IDLE > 0%"]
    STOP["Stop Hook"] -->|"Detect 429 ERROR"| ST
    PARK -->|"Auto-wake after 5h reset"| PI
```

### Engineering Highlights

| Capability | Design Detail |
| :--- | :--- |
| **Per-Conversation Alerting** | Deduplicates alerts per `conversationId` so a `/swarm` worker firing `PreInvocation` first can never swallow the coordinator's soft-landing alert. |
| **Surgical `PreToolUse` Safety Brake** | Enabled by default (`AGY_PACE_GATE_SWARM=0` to disable). Blocks **only** `swarm(action="add")` and `invoke_subagent` when the active pool is `<= 20%` (unexpired), while allowing `swarm(action="status"\|"models"\|"kill")`, file writes, and `schedule` so parking always succeeds. |
| **Zero False-Positive Transcript Parser** | Parses `transcript.jsonl` chronologically by `step_index` (resolving truncated steps via `transcript_full.jsonl`) and explicitly ignores `USER_INPUT`, `PLANNER_RESPONSE`, and `read_file` outputs — so reading docs or tests containing `[quota]` examples never corrupts live state. |
| **Weighted Rolling-7d Weekly Burn** | Computes $\sum_{w \in \text{7d}} \frac{100 - w.\text{lowest\_pct}}{100}$ instead of naively counting touched windows, so four light 1% check-ins count as `0.04` window-equivalents (0 false alarms) while heavy grinds trigger `PACE_DOWN` (`>=50%`) and `FINAL_WEEKLY_WIND_DOWN` (`>=75%`). |
| **Ground-Truth Weekly Telemetry** | Automatically detects `>6h` weekly-cap lockouts (never arms a 5-day timer, logs observed burn for calibration) and natively ingests Antigravity CLI `statusLine` `quota.gemini-weekly` JSON. |
| **Multi-Pool Isolation** | Tracks independent model pools (`gemini`, `claude`, etc.) separately so Claude Sonnet/Opus 5.5 and Gemini 4 Neon/Carbon/Hydrogen never cross-contaminate each other's weekly counters. |
| **Concurrency-Safe Storage** | Exclusive lockfile (`fcntl.flock` on macOS/Linux, `msvcrt.locking` on Windows) + unique `mkstemp` + `fsync` + atomic `os.replace`, verified under 16 simultaneous writer processes. |

---

## Reproducible Benchmarks & 7-Day Replay

Run these directly from any clone with zero setup:

```bash
python3 scripts/quota_tracker.py simulate
python3 scripts/quota_tracker.py benchmark
```

### Deterministic 7-Day Replay (`4` heavy `/swarm` runs + `2` light check-ins, Pro budget `4.0` wk-eq)

| Metric | Unpaced | Antigravity Quota Pace |
| :--- | :---: | :---: |
| `429` coordinator crashes | `4` | **`0`** |
| Frozen scheduled wakeups | `4` | **`0`** |
| Clean soft-landings (`>0%` IDLE) | `0` | **`4`** |
| Overshoot worker spawns blocked | `0` | **`4`** |
| False alarms on light check-ins | N/A | **`0`** |

### Measured Performance (macOS / Python 3.9 & 3.13)

- **Cold `PreInvocation` hook latency (400-step transcript):** `p50 = 29.5 ms`, `p95 = 30.7 ms` (0 LLM tokens on steady-state turns).
- **Concurrency stress (16 simultaneous subprocess writers):** `0` failures, `0` lost updates, exact `lowest_pct_seen` preserved.

---

## Quickstart

### Option 1: Install as a Native Antigravity Plugin (Recommended — Zero JSON Editing)

Works across **Antigravity App (desktop chat)**, **Antigravity CLI (`agy`)**, and **Antigravity IDE/Extensions**.

**macOS / Linux (Antigravity App, IDE, or CLI):**
```bash
git clone https://github.com/Khanna-Aman/Antigravity-Quota-Pace.git \
  ~/.gemini/config/plugins/antigravity-quota-pace
```

**Or via Antigravity CLI (`agy`):**
```bash
agy plugin install https://github.com/Khanna-Aman/Antigravity-Quota-Pace
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/Khanna-Aman/Antigravity-Quota-Pace.git `
  "$env:USERPROFILE\.gemini\config\plugins\antigravity-quota-pace"
```
> **Windows note:** If `python3` isn't on your PATH (or opens the Microsoft Store alias), update `python3` to `py -3` or `python` in the cloned `hooks.json`.

This automatically registers `hooks.json` (all 4 lifecycle hooks using `$PLUGIN_DATA`), `rules/AGENTS.md` (soft-landing protocol), and the `/quota-pace` skill.

#### Verify It's Working (30 Seconds)
1. **Run diagnostics:**
   ```bash
   python3 ~/.gemini/config/plugins/antigravity-quota-pace/scripts/quota_tracker.py doctor
   ```
   You should see `Result: HEALTHY`.
2. **Open a new chat in Antigravity:** You'll immediately see a 1-line `Antigravity Quota Pace` status banner at the top of the conversation (**0 LLM tokens**).

#### Disable or Uninstall Anytime
- **Disable temporarily:** Toggle **Antigravity Quota Pace** off under **Settings → Customizations → Installed** (or `agy plugin disable antigravity-quota-pace`).
- **Uninstall completely:** `rm -rf ~/.gemini/config/plugins/antigravity-quota-pace` (your existing chats and settings are untouched).

### Option 2: Standalone Manual Setup (No Plugin)

1. Copy `scripts/quota_tracker.py` to `~/.gemini/config/hooks/quota_tracker.py`:
   ```bash
   mkdir -p ~/.gemini/config/hooks
   cp scripts/quota_tracker.py ~/.gemini/config/hooks/quota_tracker.py
   chmod +x ~/.gemini/config/hooks/quota_tracker.py
   ```
2. Merge [`examples/hooks.standalone.json`](examples/hooks.standalone.json) into `~/.gemini/config/hooks.json` (on Windows, replace `python3` with `py -3` or `python`).
3. Append [`rules/AGENTS.md`](rules/AGENTS.md) to `~/.gemini/config/GEMINI.md` (or your workspace `AGENTS.md`).
4. Verify your installation:
   ```bash
   python3 ~/.gemini/config/hooks/quota_tracker.py doctor
   ```

### Optional: Antigravity CLI `statusLine` Ground-Truth Integration

To feed exact server-side `quota.gemini-weekly` telemetry from Antigravity CLI into your tracker while showing a live pace bar, point your CLI `statusLine` command to:

```bash
python3 /path/to/scripts/quota_tracker.py --statusline
```

---

## CLI & Configuration Reference

```bash
# Show formatted pacing status & burn-rate ETA
python3 scripts/quota_tracker.py status --pool all

# Machine-readable JSON status
python3 scripts/quota_tracker.py status --json

# Reset on a fresh weekly quota cycle (default Pro budget: 4.0; tune higher for Ultra)
python3 scripts/quota_tracker.py reset-week --budget 4.0

# Record a manual observation
python3 scripts/quota_tracker.py record --pct 42 --resets 2026-12-02T18:00:00Z --pool gemini

# Diagnostics, 7-day replay simulator, and latency/lock benchmark
python3 scripts/quota_tracker.py doctor
python3 scripts/quota_tracker.py simulate
python3 scripts/quota_tracker.py benchmark
```

| Environment Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_PACE_GATE_SWARM` | `1` | Set to `0` to disable the `PreToolUse` safety brake on `swarm(add)` / `invoke_subagent`. |
| `AGY_PACE_SOFT_LAND_PCT` | `20` | Remaining `%` threshold that triggers soft-landing alerts and the spawn safety brake. |
| `AGY_PACE_SCOPE_DIR` | `""` | Optional workspace root path; hooks no-op outside this directory tree. |
| `AGY_PACE_STATE_FILE` | `$PLUGIN_DATA/quota_tracker.json` or `~/.gemini/config/quota_tracker.json` | Override where pacing state JSON and `.lock` files are stored. |

### Plan-Tier Notes
- **Google AI Pro (verified):** Default `--budget 4.0` window-equivalents is tuned conservatively for heavy Pro autonomy.
- **Google AI Ultra / Enterprise:** Run `reset-week --budget <N>` (e.g. `8.0` or `12.0`) to match your higher weekly ceiling; actual 5h soft-landing (`<=20%`) works identically on every tier.
- **Free & Google AI Plus:** These plans use a weekly-only quota without 5-hour refreshes; `>6h` reset timestamps are automatically tracked as weekly caps rather than 5-hour windows.
- **Post-reset cache quirk:** Right after a 5-hour reset (`reset + 90s`), `swarm(action="models")` can display the previous expired `quota_resets` timestamp for 1–3 minutes until the next inference refreshes it. `quota_tracker.py` ignores expired reset timestamps (`now >= resets_at`) so stale cache reads never trigger false alerts or block spawning.

---

## Terms of Service & Responsible Use

- **Independent Community Project:** Not affiliated with, endorsed by, or sponsored by Google.
- **Compliant with Google Antigravity Additional Terms of Service (`antigravity.google/terms`, Clause 6):**
  - Uses **only** documented, user-facing Antigravity customization mechanisms (`hooks.json`, `plugin.json`, `rules/`, `skills/`, `statusLine`, `schedule`, and `swarm`).
  - **Never** extracts or reads OAuth tokens/credentials, **never** modifies or bypasses the Antigravity runtime, **never** proxies model traffic, and **never** pools entitlements across users.
- **Responsible Autonomy:** This tool is designed to *reduce* `429` traffic by landing gracefully above `0%`. Do not configure tight background polling loops or aggressive `429` retry loops. Per Google's Terms of Service, you remain responsible for supervising autonomous AI agents and complying with third-party model terms (such as Anthropic's Commercial Terms when selecting Claude models).

---

## Development & Testing

```bash
# Run full unit, integration & concurrency test suite (zero external deps)
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE) © 2026 Aman Khanna
