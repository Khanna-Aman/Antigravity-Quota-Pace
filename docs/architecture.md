# Architecture & Reliability Specification

This document describes the internal hook lifecycle, concurrency-safe state store, weighted rolling-7d pacing math, transcript-poisoning defenses, and tier/environment configuration of **Antigravity Quota Pace** (`scripts/quota_tracker.py`).

## 1. Hook Lifecycle & Telemetry Flow

`Antigravity Quota Pace` binds to all four official Google Antigravity lifecycle hooks (`hooks.json`) plus the optional CLI `statusLine` stream (`--statusline`). Every hook is **fail-open**: malformed stdin, invalid environment values, or transient filesystem errors always return an allow/empty JSON payload with exit code `0` so the host conversation is never bricked.

```mermaid
flowchart LR
    SS["SessionStart Hook"] -->|"0-token user_markdown banner"| UI["Antigravity App / CLI / IDE"]
    PI["PreInvocation Hook"] -->|"Chronological JSONL scan"| ST[("Locked State Store: quota_tracker.json")]
    SL["CLI statusLine (--statusline)"] -->|"Ground-truth weekly JSON"| ST
    ST -->|"Once per conversationId alert"| PI
    PT["PreToolUse Hook (swarm / invoke_subagent)"] -->|"Check active pool <= 20%"| ST
    PT -->|"Deny spawn, allow status/kill/write/schedule"| PARK["Soft-Landing Sequence: HANDOFF + schedule(reset+90s) + IDLE"]
    STOP["Stop Hook"] -->|"Record 429 / RESOURCE_EXHAUSTED"| ST
    PARK -->|"Auto-wake past 5h reset"| PI
```

### Hook Responsibilities

| Hook / Mode | Trigger | State Mutation | Output Contract |
| :--- | :--- | :--- | :--- |
| `--hook-session-start` | New conversation | Read-only | `injectSteps` with empty `systemMessage` + `metadata.user_markdown` (0 LLM tokens) |
| `--hook-pre-invocation` | Before model turn | Locked read/write | `{}` on steady state; one-shot `systemMessage` alert on threshold transition per `conversationId` |
| `--hook-pre-tool-use` | `swarm` or `invoke_subagent` | Locked write if mid-turn transcript drop observed | `{"decision": "allow"}` or `{"decision": "deny", "reason": "..."}` |
| `--hook-stop` | Turn termination | Locked write on `ERROR` + `429` regex | `{}` |
| `--statusline` | Antigravity CLI HUD tick | Locked read/write | Compact 1-line pace summary (`Pace(gemini): ...`) |

### Per-Conversation Alert Deduplication

Multi-agent `/swarm` sessions invoke `PreInvocation` concurrently across workers and the coordinator. State tracks a bounded map `alerts_sent[conversationId]` (up to 64 conversations, 16 keys each) rather than a single global key. A worker receiving a transition alert first cannot swallow the coordinator's soft-landing alert, and quota fluctuations around a threshold never re-emit the same alert key within the same window.

### Surgical `PreToolUse` Safety Brake

Enabled by default (`AGY_PACE_GATE_SWARM=1`). When the active pool is at or below `AGY_PACE_SOFT_LAND_PCT` (default `20%`) and its reset timestamp is still in the future, `PreToolUse`:

- **Blocks:** `swarm(action="add")` and `invoke_subagent`.
- **Allows:** `swarm(action="status"|"models"|"kill")`, `write_file`, `edit_file`, `manage_task`, `schedule`, and all read-only tools so the coordinator can always write `HANDOFF.md`, cancel heartbeat crons, arm a wakeup timer, and exit cleanly in `IDLE`.
- **Mid-turn freshness:** Before deciding, `PreToolUse` scans `transcriptPath` if supplied so a mid-turn `swarm(action="models")` reading below `20%` is enforced before the next `PreInvocation` hook fires.

---

## 2. Atomic Lock & Crash-Safe State Store

Multiple `/swarm` workers, CLI commands, and hooks can access `quota_tracker.json` simultaneously. All state mutations run inside `state_lock(path)` followed by an atomic temp-file swap in `save_state(state, path)`.

```mermaid
sequenceDiagram
    participant W1 as "Writer Process A"
    participant LK as "Advisory Lock (.lock)"
    participant TMP as "Unique Temp File (.tmp)"
    participant ST as "quota_tracker.json"
    participant W2 as "Writer Process B"
    W1->>LK: "Acquire exclusive lock (fcntl.flock / msvcrt.locking)"
    W2->>LK: "Block or retry up to 15s"
    W1->>ST: "Read and migrate v1/v2 JSON"
    W1->>TMP: "mkstemp + write + flush + fsync"
    W1->>ST: "Atomic os.replace (6-attempt retry on Windows PermissionError)"
    W1->>LK: "Release lock"
    LK-->>W2: "Lock granted"
    W2->>ST: "Read latest state (0 lost updates)"
```

### Cross-Platform Guarantees

- **POSIX (macOS & Linux):** Blocking exclusive advisory lock via `fcntl.flock(fd, LOCK_EX)`.
- **Windows:** Non-blocking 1-byte lock via `msvcrt.locking(fd, LK_NBLCK, 1)` with a 20 ms retry loop up to a 15-second deadline, plus exponential backoff (`5 ms` to `160 ms`) on `os.replace` to survive transient antivirus or reader handles.
- **Schema Migration (v1 to v2):** Legacy flat `windows` arrays automatically migrate into `pools["gemini"]["windows"]` on read, with null-safe coercion for missing or `null` numeric fields.

---

## 3. Weighted Rolling-7d Pacing Math & State Machine

Naive window counters fail on light usage: four 1% check-ins across four days look identical to four full 100% grinds. `Antigravity Quota Pace` weights each 5-hour window by its observed depth in the rolling 7-day horizon (`ROLLING_WEEK_SECS = 604800`):

$$\text{burn}_{\text{7d}}(p) = \sum_{w \in W_{\text{7d}}(p)} \frac{100 - \text{clamp}(w.\text{lowest\_pct\_seen}, 0, 100)}{100}$$

Windows with `resets_at_utc` older than `max(now - 7d, week_started_utc - 6h)` are pruned automatically. Windows within `WINDOW_MATCH_TOLERANCE_SECS = 1800` (30 minutes) of an existing `resets_at_utc` merge into that window to absorb server clock jitter.

```mermaid
stateDiagram-v2
    [*] --> FULL_GRIND
    FULL_GRIND --> PACE_DOWN_CONSOLIDATE: "burn / budget >= 0.50 OR weekly_cap <= 50%"
    PACE_DOWN_CONSOLIDATE --> FINAL_WEEKLY_WIND_DOWN: "burn / budget >= 0.75 OR weekly_cap <= 25%"
    FINAL_WEEKLY_WIND_DOWN --> WEEKLY_CAP_EXHAUSTED: "weekly_cap <= 10%"
    WEEKLY_CAP_EXHAUSTED --> FULL_GRIND: "reset-week or weekly cap expires"
    FINAL_WEEKLY_WIND_DOWN --> FULL_GRIND: "reset-week or 7d horizon rolls"
```

### Additional Telemetry Rules

- **Multi-pool isolation:** `infer_pool(model_name)` separates `gemini` (`gemini`, `neon`, `carbon`, `hydrogen`, `argon`, `flash`), `claude` (`claude`, `sonnet`, `opus`, `haiku`), and other model families into independent `pools[pool]` buckets.
- **Weekly-cap lockout detection (`>6h`):** Any observation whose `resets_at_utc` is more than `6` hours ahead of `now` (or tagged `weekly` in `statusLine`) is recorded under `pools[pool]["weekly_cap"]` instead of as a 5-hour window. Alerts explicitly instruct the agent **not** to arm a multi-day timer, and lockouts at `<= 5%` are appended to `observed_weekly_caps` (last 12) for empirical budget calibration.
- **Burn-rate ETA:** Once a window spans `>= 60` seconds with positive depletion (`first_pct_seen - latest_pct > 0`), `compute_burn_rate` reports `%/h` and estimated minutes to `soft_land_pct`.
- **Expired-window / post-reset cache immunity:** Immediately after a 5-hour reset (`reset + 90s`), `swarm(action="models")` can surface the prior expired `quota_resets` timestamp for 1 to 3 minutes. Observations with `now >= resets_at_utc` are treated as expired and never trigger alerts or spawn blocks.

---

## 4. Prompt & Transcript Poisoning Defenses

Autonomous agents routinely read documentation, test fixtures, diffs, and user prompts containing `[quota]` strings. `scan_transcript_for_quota` enforces four layers of defense:

1. **Step-type allowlisting:** Explicitly skips `USER_INPUT`, `PLANNER_RESPONSE`, and `THOUGHT` steps.
2. **File-read heuristic guard:** `_looks_like_file_read_output` rejects `read_file` outputs (`Showing lines ...` and numbered `File: ...\n1:` payloads).
3. **Chronological ordering & full-step resolution:** Reads the tail `192 KiB` of `transcript.jsonl`, sorts by `step_index`, and resolves any `truncated_fields` steps from `transcript_full.jsonl` (`512 KiB` tail).
4. **Structured JSON first, minimum-per-pool aggregation:** Parses structured JSON snapshots before regex fallback and retains the **minimum** remaining `%` per `(pool, resets_iso)` so a high-quota sibling model never masks a depleted primary model.

---

## 5. Configuration, Plan Tiers & Compliance Boundary

### Environment Variables

| Variable | Default | Behavior |
| :--- | :--- | :--- |
| `AGY_PACE_GATE_SWARM` | `1` | Set to `0`, `false`, `no`, or `off` to disable the `PreToolUse` safety brake |
| `AGY_PACE_SOFT_LAND_PCT` | `20` | Soft-landing and spawn-brake threshold (`1` to `95`, malformed values fail open to `20`) |
| `AGY_PACE_SCOPE_DIR` | `""` | Optional workspace root directory; hooks return `{}` / `allow` outside this tree |
| `AGY_PACE_STATE_FILE` | `$PLUGIN_DATA/quota_tracker.json` or `~/.gemini/config/quota_tracker.json` | Explicit override for state JSON and `.lock` path |

### Plan-Tier Tuning

- **Google AI Pro:** Default `--budget 4.0` window-equivalents is tuned conservatively for multi-window autonomy.
- **Google AI Ultra / Enterprise:** Run `python3 scripts/quota_tracker.py reset-week --budget 8.0` (or `12.0`); the 5-hour soft-landing threshold (`<= 20%`) operates identically across tiers.
- **Free & Google AI Plus:** Weekly-only quotas (`>6h` resets) are automatically routed to `weekly_cap` tracking.

### Responsible Use & Security Boundary

- **Zero network / zero credential access:** `scripts/quota_tracker.py` imports only Python 3.9+ stdlib modules, opens zero sockets, and reads zero OAuth tokens, cookies, or browser profiles.
- **Documented customization surfaces only:** Uses `plugin.json`, `hooks.json`, `rules/`, `skills/`, `statusLine`, `schedule`, and `swarm` without modifying or proxying the Antigravity runtime.
