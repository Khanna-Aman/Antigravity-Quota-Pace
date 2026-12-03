<p align="center">
  <img src="assets/logo.svg" alt="Antigravity Quota Pace logo" width="76" height="76">
</p>

<h1 align="center">Antigravity Quota Pace</h1>

<p align="center">
  <a href="https://github.com/Khanna-Aman/Antigravity-Quota-Pace/actions/workflows/ci.yml"><img src="https://github.com/Khanna-Aman/Antigravity-Quota-Pace/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-3776AB.svg" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/runtime%20deps-0%20(stdlib)-10B981.svg" alt="Zero Runtime Dependencies">
  <img src="https://img.shields.io/badge/surfaces-App%20%7C%20CLI%20%7C%20IDE-F59E0B.svg" alt="Antigravity Surfaces">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-64748B.svg" alt="MIT License"></a>
</p>

**Zero-dependency Google Antigravity plugin (App, CLI & IDE) that stops autonomous `/goal` and `/swarm` runs from hitting `429` wakeup freezes or silently exhausting rolling weekly quotas.**

```text
$ python3 scripts/quota_tracker.py status
Antigravity Quota Pace [gemini]: [###-------] `1.20/4.00 wk-eq` (`FULL_GRIND`) | 5h `62%` (resets `2026-12-03T08:17:12Z` in 2h 40m)
```

## Live Telemetry & Verified Benchmarks

Both figures below are generated directly from `scripts/quota_tracker.py simulate --json` and `benchmark --workers 12 --runs 20 --json` via [`tools/generate_charts.py`](tools/generate_charts.py) (dev-only; runtime stays 100% Python 3.9+ stdlib).

![7-Day Rolling Burn and Soft-Landing Replay](docs/assets/replay_7day_pacing.png)

![Cold-Start Latency, 12-Worker Atomic Lock Stress, and Live CLI HUD](docs/assets/benchmark_ops_hud.png)

### Failure Modes Eliminated (Deterministic 7-Day Replay & Stress Proof)

| Check / Failure Mode | Unpaced Baseline | Antigravity Quota Pace | Mechanism |
| :--- | :---: | :---: | :--- |
| Coordinator `429` crashes (4 heavy `/swarm` runs) | `4` | **`0`** | `PreToolUse` blocks `swarm(add)` & `invoke_subagent` at `<=20%` |
| Frozen scheduled wakeups | `4` | **`0`** | Allows `write_file`/`schedule`/`kill` so coordinator parks in `IDLE > 0%` |
| Clean soft-landings (`>0%` IDLE) | `0` | **`4`** | Per-`conversationId` transition alerts (`HANDOFF.md` + `reset + 90s` timer) |
| False alarms on 2 light check-ins (`3%` each) | N/A | **`0`** | Weighted rolling-7d burn: `sum((100 - lowest_pct) / 100)` (`3.32` vs `4.06` wk-eq) |
| Cold `PreInvocation` latency (20 runs, 400 steps) | N/A | **`33.5 ms` p50 / `37.5 ms` p95** | Tail-window JSONL parser + `0` LLM tokens on steady turns |
| 12-worker simultaneous writer stress (`fcntl`) | Race / lost writes | **`0` failures (`51%` exact min)** | Exclusive `fcntl`/`msvcrt` lock + `mkstemp`/`fsync`/retry `os.replace` |

Full hook lifecycle diagrams, lock sequencing, rolling-7d state machine, transcript-poisoning guards, and tier tuning live in [`docs/architecture.md`](docs/architecture.md).

## Operator Quickstart

### 1. Native Plugin Install (Recommended, Zero JSON Editing)

```bash
# macOS / Linux (Antigravity App, IDE, or CLI)
git clone https://github.com/Khanna-Aman/Antigravity-Quota-Pace.git \
  ~/.gemini/config/plugins/antigravity-quota-pace

# Or via Antigravity CLI
agy plugin install https://github.com/Khanna-Aman/Antigravity-Quota-Pace
```

```powershell
# Windows (PowerShell; swap python3 -> py -3 in hooks.json if Microsoft Store alias intercepts python3)
git clone https://github.com/Khanna-Aman/Antigravity-Quota-Pace.git `
  "$env:USERPROFILE\.gemini\config\plugins\antigravity-quota-pace"
```

This registers `hooks.json` (`SessionStart`, `PreInvocation`, `PreToolUse`, `Stop`), `rules/AGENTS.md` (soft-landing runbook), and the `/quota-pace` skill. For manual non-plugin installs, copy `scripts/quota_tracker.py` to `~/.gemini/config/hooks/` and merge [`examples/hooks.standalone.json`](examples/hooks.standalone.json).

### 2. Verify in 30 Seconds

```bash
python3 ~/.gemini/config/plugins/antigravity-quota-pace/scripts/quota_tracker.py doctor
```

Expected output: `Result: HEALTHY`. Opening a new Antigravity chat immediately renders a 0-token `Antigravity Quota Pace` status banner. Disable anytime via `agy plugin disable antigravity-quota-pace` or remove the cloned plugin directory.

## CLI & Environment Controls

```bash
python3 scripts/quota_tracker.py status --pool all          # Multi-pool status + burn-rate ETA (--json supported)
python3 scripts/quota_tracker.py reset-week --budget 4.0    # Reset weekly cycle (4.0 Pro default; 8.0-12.0 for Ultra)
python3 scripts/quota_tracker.py record --pct 42 --resets 2026-12-03T18:00:00Z --pool gemini
python3 scripts/quota_tracker.py --statusline               # Ingest Antigravity CLI ground-truth weekly JSON
python3 scripts/quota_tracker.py simulate                   # Reproducible 7-day Unpaced vs Paced replay (--json)
python3 scripts/quota_tracker.py benchmark --workers 12     # Cold hook latency + lock stress test (--json)
```

| Environment Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_PACE_GATE_SWARM` | `1` | Set `0` to disable the `PreToolUse` spawn brake |
| `AGY_PACE_SOFT_LAND_PCT` | `20` | Remaining `%` threshold for soft-landing alerts & spawn gating |
| `AGY_PACE_SCOPE_DIR` | `""` | Optional workspace root filter (hooks no-op outside tree) |
| `AGY_PACE_STATE_FILE` | `$PLUGIN_DATA/quota_tracker.json` or `~/.gemini/config/quota_tracker.json` | Custom state JSON & `.lock` file path |

## Local Verification & Chart Regeneration

```bash
# Zero-dependency runtime test suite (Python 3.9+ stdlib only, 24 tests)
python3 -m unittest discover -s tests -v

# Optional dev checks (ruff + mypy strict + reproducible chart generation)
uvx ruff check scripts/ tests/ tools/
uvx mypy scripts/quota_tracker.py tests/test_quota_tracker.py
python3 tools/generate_charts.py --workers 12 --runs 20
```

## Compliance & License

Independent community project, not affiliated with or endorsed by Google. Uses only documented Antigravity customization surfaces (`plugin.json`, `hooks.json`, `rules/`, `skills/`, `statusLine`, `schedule`, `swarm`), with zero network calls and zero credential access (see [`SECURITY.md`](SECURITY.md)). Licensed under [MIT](LICENSE).
