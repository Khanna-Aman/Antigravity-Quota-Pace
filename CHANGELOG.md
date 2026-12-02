# Changelog

All notable changes to **Antigravity Quota Pace** will be documented in this file.

## [1.0.0] - 2026-12-02

### Added
- Native Antigravity Plugin packaging (`plugin.json`, `hooks.json`, `rules/AGENTS.md`, `skills/quota-pace/SKILL.md`).
- Full 4-hook lifecycle coverage:
  - `SessionStart`: 0-token UI-only quota banner (`metadata.user_markdown`).
  - `PreInvocation`: `<30ms` chronological JSONL transcript parser with per-`conversationId` alert deduplication.
  - `PreToolUse`: Surgical safety brake blocking `swarm(action="add")` and `invoke_subagent` below `20%` (enabled by default; `AGY_PACE_GATE_SWARM=0` override) while keeping parking tools allowed.
  - `Stop`: Automatic `429` / `RESOURCE_EXHAUSTED` limit-hit recording.
- Weighted rolling 7-day weekly burn model (`sum((100 - lowest_pct)/100)`) with Pro-first default (`4.0` wk-eq) and configurable `--budget` for Ultra / lighter usage.
- Independent multi-pool tracking (`gemini`, `claude`, etc.).
- Automatic `>6h` weekly-cap detection and Antigravity CLI `statusLine` (`--statusline`) ground-truth weekly telemetry ingestion.
- Live burn-rate ETA (`%/hr` and time to soft-landing), `doctor`, deterministic 7-day `simulate` replay, and multi-process `benchmark` CLI subcommands.
- Cross-platform exclusive file locking (`fcntl` / `msvcrt`) + atomic `mkstemp`/`fsync`/`os.replace` writes.
- Zero-dependency test suite (`tests/test_quota_tracker.py`) and GitHub Actions CI matrix across Linux, macOS, and Windows (Python 3.9–3.13).
