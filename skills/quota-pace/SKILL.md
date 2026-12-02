---
name: quota-pace
description: >-
  Inspect Antigravity Quota Pace status, burn rate, weekly rolling-7d budget,
  doctor diagnostics, or reset the weekly cycle. Use when the user asks about
  remaining quota pace, soft-landing guardrails, or resetting their weekly counter.
---

# Antigravity Quota Pace Skill

Use the bundled `scripts/quota_tracker.py` script (located relative to this plugin root, or at `~/.gemini/config/hooks/quota_tracker.py` for standalone installs) to manage and inspect quota pacing.

## Common Operations

1. **Check live pacing status & burn-rate ETA:**
   ```bash
   python3 ./scripts/quota_tracker.py status --pool all
   ```
   Add `--json` for machine-readable output.

2. **Run environment & lock diagnostics:**
   ```bash
   python3 ./scripts/quota_tracker.py doctor
   ```

3. **Reset on a fresh weekly quota reset (or tune budget for Ultra / Pro):**
   ```bash
   python3 ./scripts/quota_tracker.py reset-week --budget 4.0
   ```
   - Paid Google AI Pro default: `--budget 4.0` window-equivalents.
   - Higher-allowance tiers (e.g. Google AI Ultra): increase `--budget` (e.g. `8.0` or `12.0`).

4. **Manually record an observed quota sample:**
   ```bash
   python3 ./scripts/quota_tracker.py record --pct 42 --resets 2026-12-02T18:00:00Z --pool gemini
   ```

5. **Run the deterministic 7-day replay or latency/concurrency benchmark:**
   ```bash
   python3 ./scripts/quota_tracker.py simulate
   python3 ./scripts/quota_tracker.py benchmark
   ```
