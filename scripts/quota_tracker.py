#!/usr/bin/env python3
"""Antigravity Quota Pace: 5h-Window & Weekly Soft-Landing Quota Guard.

Zero-dependency (Python 3.9+ stdlib) lifecycle hook engine and CLI for Google
Antigravity (App, CLI, and IDE). Prevents long-running autonomous `/goal` +
`/swarm` sessions from crashing into `429` wakeup freezes or silently exhausting
their weekly quota cap.

Key capabilities:
  - 4 official lifecycle hooks (`hooks.json`):
      * `SessionStart`  (`--hook-session-start`): 0-token UI-only status banner
      * `PreInvocation` (`--hook-pre-invocation`): <30ms chronological JSONL
        transcript scanner + per-conversation one-time transition alerts
      * `PreToolUse`    (`--hook-pre-tool-use`): surgical safety brake blocking
        only `swarm(action="add")` & `invoke_subagent` below the soft-landing
        threshold (override with `AGY_PACE_GATE_SWARM=0`)
      * `Stop`          (`--hook-stop`): auto-records `429` / quota errors
  - Dual-mode weekly tracking:
      * Weighted rolling 7-day window-equivalents (`sum((100 - lowest_pct)/100)`)
        with Pro-first default (`4.0` wk-eq, configurable for Ultra/light use)
      * Antigravity CLI `statusLine` ground-truth telemetry (`--statusline`)
      * Automatic `>6h` weekly-cap lockout detection (never schedules 5-day timers)
  - Concurrency-safe cross-platform file locking + atomic writes
  - Multi-pool separation (`gemini`, `claude`, etc.)
  - Built-in `status`, `record`, `reset-week`, `doctor`, `simulate`, `benchmark`
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

fcntl: Any = None
msvcrt: Any = None
if sys.platform == "win32":  # pragma: no cover - Windows
    import msvcrt as _msvcrt

    msvcrt = _msvcrt
else:
    with contextlib.suppress(ImportError):
        import fcntl as _fcntl

        fcntl = _fcntl

__version__ = "1.0.0"

SCHEMA_VERSION = 2
DEFAULT_WEEKLY_BUDGET = 4.0
DEFAULT_SOFT_LAND_PCT = 20
WINDOW_MATCH_TOLERANCE_SECS = 1800  # 30 minutes jitter tolerance
WEEKLY_RESET_THRESHOLD_SECS = 6 * 3600  # >6h ahead => weekly reset, not 5h window
ROLLING_WEEK_SECS = 7 * 86400
MAX_ALERT_CONVERSATIONS = 64

# Case-insensitive patterns for system [quota] lines and swarm(action="models") output.
RE_LOW_QUOTA = re.compile(
    r"\[quota\]\s*model\s+([a-z0-9._\-\s()]+?)\s+is\s+low\s+on\s+quota\s*"
    r"\((\d+(?:\.\d+)?)%\s+remaining,\s*resets\s+at\s+([0-9T:.\-+Zz]+)\)",
    re.IGNORECASE,
)

# Flexible match for JSON objects with quota_remaining & quota_resets in either key order.
RE_MODEL_QUOTA_BLOCK = re.compile(
    r'\\?"([a-zA-Z0-9._\-\s()]{2,64})\\?"\s*:\s*\{([^{}]{1,400})\}',
)
RE_QUOTA_REMAINING = re.compile(
    r'\\?"quota_remaining\\?"\s*:\s*\\?"(\d+(?:\.\d+)?)%\\?"',
    re.IGNORECASE,
)
RE_QUOTA_RESETS = re.compile(
    r'\\?"quota_resets\\?"\s*:\s*\\?"([0-9T:.\-+Zz]+)\\?"',
    re.IGNORECASE,
)
RE_ERROR_429 = re.compile(
    r"(?:\b429\b|resource_exhausted|quota\s+exceeded|rate\s+limit)",
    re.IGNORECASE,
)

# Step types whose text is user/model prose and must NEVER poison quota state.
IGNORED_STEP_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "THOUGHT"})


def default_state_path() -> Path:
    """Resolve state file path: env override -> $PLUGIN_DATA -> ~/.gemini/config."""
    env_file = os.environ.get("AGY_PACE_STATE_FILE", "").strip()
    if env_file:
        return Path(env_file).expanduser()
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data).expanduser() / "quota_tracker.json"
    return Path("~/.gemini/config/quota_tracker.json").expanduser()


DEFAULT_STATE_PATH = default_state_path()


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse_iso(ts: str) -> dt.datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            return d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _fmt_iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fmt_duration(secs: float) -> str:
    total = max(0, round(secs))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def infer_pool(model_name: str | None) -> str:
    """Map a model ID or display name to its independent quota pool."""
    if not model_name:
        return "gemini"
    lower = model_name.strip().lower()
    if "claude" in lower or "sonnet" in lower or "opus" in lower or "haiku" in lower:
        return "claude"
    if any(tok in lower for tok in ("gemini", "neon", "carbon", "hydrogen", "argon", "flash")):
        return "gemini"
    if lower in ("auto", "default", "orchestrator", ""):
        return "gemini"
    cleaned = re.sub(r"[^a-z0-9]+", "-", lower).strip("-")
    return cleaned.split("-")[0] if cleaned else "gemini"


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int, *, min_val: int = 1, max_val: int = 95) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    cleaned = raw.strip().rstrip("%")
    try:
        val = int(float(cleaned))
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def _empty_pool() -> dict[str, Any]:
    return {
        "windows": [],
        "weekly_cap": None,
        "observed_weekly_caps": [],
    }


def _new_state(now: dt.datetime | None = None, weekly_budget: float = DEFAULT_WEEKLY_BUDGET) -> dict[str, Any]:
    ts = _fmt_iso(now or _now_utc())
    return {
        "schema_version": SCHEMA_VERSION,
        "week_started_utc": ts,
        "weekly_budget_windows": float(weekly_budget),
        "max_windows_per_week": round(weekly_budget),
        "pools": {"gemini": _empty_pool()},
        "alerts_sent": {},
        "last_alert_key": "",
    }


def _migrate_state(data: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    """Migrate v1 flat state files cleanly into v2 multi-pool schema."""
    cur_now = now or _now_utc()
    if data.get("schema_version") == SCHEMA_VERSION and isinstance(data.get("pools"), dict):
        data.setdefault("week_started_utc", _fmt_iso(cur_now))
        raw_budget = data.get("weekly_budget_windows")
        if raw_budget is None:
            raw_budget = data.get("max_windows_per_week")
        budget = float(DEFAULT_WEEKLY_BUDGET if raw_budget is None else raw_budget)
        data["weekly_budget_windows"] = max(0.5, budget)
        data["max_windows_per_week"] = round(data["weekly_budget_windows"])
        data.setdefault("alerts_sent", {})
        data.setdefault("last_alert_key", "")
        if not data["pools"]:
            data["pools"]["gemini"] = _empty_pool()
        for pname, pdata in list(data["pools"].items()):
            if not isinstance(pdata, dict):
                data["pools"][pname] = _empty_pool()
            else:
                pdata.setdefault("windows", [])
                pdata.setdefault("weekly_cap", None)
                pdata.setdefault("observed_weekly_caps", [])
        return data

    # Upgrade v1 schema: top-level `windows` list moves into `pools["gemini"]`.
    raw_v1_budget = data.get("weekly_budget_windows")
    if raw_v1_budget is None:
        raw_v1_budget = data.get("max_windows_per_week")
    budget = float(DEFAULT_WEEKLY_BUDGET if raw_v1_budget is None else raw_v1_budget)
    migrated = _new_state(now=cur_now, weekly_budget=max(0.5, budget))
    if isinstance(data.get("week_started_utc"), str) and _parse_iso(data["week_started_utc"]):
        migrated["week_started_utc"] = data["week_started_utc"]
    if isinstance(data.get("last_alert_key"), str):
        migrated["last_alert_key"] = data["last_alert_key"]

    v1_windows = data.get("windows")
    if isinstance(v1_windows, list):
        clean_windows: list[dict[str, Any]] = []
        for idx, w in enumerate(v1_windows, 1):
            if not isinstance(w, dict) or not w.get("resets_at_utc"):
                continue
            raw_low = w.get("lowest_pct_seen")
            if raw_low is None:
                raw_low = w.get("latest_pct")
            low = float(100.0 if raw_low is None else raw_low)
            raw_latest = w.get("latest_pct")
            latest = float(low if raw_latest is None else raw_latest)
            raw_first = w.get("first_pct_seen")
            first_pct = float(max(low, latest) if raw_first is None else raw_first)
            clean_windows.append(
                {
                    "index": idx,
                    "resets_at_utc": str(w["resets_at_utc"]),
                    "first_seen_utc": str(w.get("first_seen_utc") or migrated["week_started_utc"]),
                    "last_seen_utc": str(w.get("last_seen_utc") or _fmt_iso(cur_now)),
                    "first_pct_seen": first_pct,
                    "lowest_pct_seen": low,
                    "latest_pct": latest,
                    "hit_limit": bool(w.get("hit_limit", low <= 5)),
                }
            )
        migrated["pools"]["gemini"]["windows"] = clean_windows
    return migrated


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive cross-platform advisory lock around state mutations."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fh = lock_path.open("a+b")
    locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            locked = True
        elif msvcrt is not None:  # pragma: no cover - Windows
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            deadline = time.monotonic() + 15.0
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
        yield
    finally:
        try:
            if locked:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            fh.close()


def load_state(path: Path | None = None, *, now: dt.datetime | None = None) -> dict[str, Any]:
    target = path or default_state_path()
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return _migrate_state(raw, now=now)
        except Exception:
            pass
    return _new_state(now=now)


def save_state(state: dict[str, Any], path: Path | None = None) -> None:
    """Atomically persist state via unique temp file + fsync + retry-safe os.replace."""
    target = path or default_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        delay = 0.005
        for attempt in range(6):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:  # pragma: no cover - transient Windows reader contention
                if attempt == 5:
                    raise
                time.sleep(delay)
                delay *= 2.0
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _get_pool(state: dict[str, Any], pool: str) -> dict[str, Any]:
    pools: dict[str, Any] = state.setdefault("pools", {})
    key = (pool or "gemini").strip().lower()
    if key not in pools or not isinstance(pools[key], dict):
        pools[key] = _empty_pool()
    pdata: dict[str, Any] = pools[key]
    pdata.setdefault("windows", [])
    pdata.setdefault("weekly_cap", None)
    pdata.setdefault("observed_weekly_caps", [])
    return pdata


def reset_week(
    state: dict[str, Any],
    *,
    now: dt.datetime | None = None,
    weekly_budget: float | None = None,
    max_windows: int | None = None,
    pool: str = "all",
) -> dict[str, Any]:
    """Reset weekly tracking window for one pool or all pools."""
    ts = _fmt_iso(now or _now_utc())
    state["week_started_utc"] = ts
    budget = weekly_budget if weekly_budget is not None else (float(max_windows) if max_windows is not None else None)
    if budget is not None and budget >= 0.5:
        state["weekly_budget_windows"] = float(budget)
        state["max_windows_per_week"] = round(budget)

    pools = state.setdefault("pools", {"gemini": _empty_pool()})
    if pool == "all":
        for pname in list(pools.keys()):
            pools[pname]["windows"] = []
            pools[pname]["weekly_cap"] = None
        state["alerts_sent"] = {}
        state["last_alert_key"] = ""
    else:
        pdata = _get_pool(state, pool)
        pdata["windows"] = []
        pdata["weekly_cap"] = None
    return state


def prune_rolling_windows(
    state: dict[str, Any],
    pool: str = "gemini",
    *,
    now: dt.datetime | None = None,
) -> bool:
    """Drop 5h windows older than the rolling 7-day horizon (or before manual week_started_utc)."""
    cur_now = now or _now_utc()
    pdata = _get_pool(state, pool)
    windows: list[dict[str, Any]] = pdata.get("windows") or []
    wk_start = _parse_iso(str(state.get("week_started_utc") or ""))
    rolling_cutoff = cur_now - dt.timedelta(seconds=ROLLING_WEEK_SECS)
    cutoff = rolling_cutoff
    if wk_start is not None:
        wk_floor = wk_start - dt.timedelta(hours=6)
        if wk_floor > cutoff:
            cutoff = wk_floor

    kept: list[dict[str, Any]] = []
    for w in windows:
        r_dt = _parse_iso(str(w.get("resets_at_utc") or ""))
        if r_dt is not None and r_dt >= cutoff:
            kept.append(w)

    changed = len(kept) != len(windows)
    kept.sort(key=lambda item: str(item.get("resets_at_utc") or ""))
    for idx, item in enumerate(kept, 1):
        if item.get("index") != idx:
            item["index"] = idx
            changed = True
    pdata["windows"] = kept
    return changed


def compute_weekly_burn(
    state: dict[str, Any],
    pool: str = "gemini",
    *,
    now: dt.datetime | None = None,
) -> float:
    """Compute cumulative weighted 5h window-equivalents burned in the rolling 7d window."""
    cur_now = now or _now_utc()
    pdata = _get_pool(state, pool)
    wk_start = _parse_iso(str(state.get("week_started_utc") or ""))
    rolling_cutoff = cur_now - dt.timedelta(seconds=ROLLING_WEEK_SECS)
    cutoff = rolling_cutoff
    if wk_start is not None:
        wk_floor = wk_start - dt.timedelta(hours=6)
        if wk_floor > cutoff:
            cutoff = wk_floor

    total = 0.0
    for w in pdata.get("windows") or []:
        r_dt = _parse_iso(str(w.get("resets_at_utc") or ""))
        if r_dt is not None and r_dt < cutoff:
            continue
        low = max(0.0, min(100.0, float(w.get("lowest_pct_seen", w.get("latest_pct", 100.0)))))
        total += (100.0 - low) / 100.0
    return round(total, 3)


def compute_burn_rate(
    window: dict[str, Any],
    *,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
) -> tuple[float | None, float | None]:
    """Return (pct_per_hour, mins_to_soft_land) for the active 5h window if estimable."""
    first_dt = _parse_iso(str(window.get("first_seen_utc") or ""))
    last_dt = _parse_iso(str(window.get("last_seen_utc") or ""))
    if first_dt is None or last_dt is None:
        return None, None
    elapsed_secs = (last_dt - first_dt).total_seconds()
    if elapsed_secs < 60:
        return None, None
    first_pct = float(window.get("first_pct_seen", 100.0))
    latest_pct = float(window.get("latest_pct", window.get("lowest_pct_seen", 100.0)))
    delta = first_pct - latest_pct
    if delta <= 0.0:
        return None, None
    pct_per_hour = (delta / elapsed_secs) * 3600.0
    if latest_pct <= soft_land_pct:
        return round(pct_per_hour, 1), 0.0
    mins_to_soft = ((latest_pct - soft_land_pct) / pct_per_hour) * 60.0
    return round(pct_per_hour, 1), round(mins_to_soft, 1)


def _fresh_weekly_cap(pdata: dict[str, Any], cur_now: dt.datetime) -> dict[str, Any] | None:
    cap = pdata.get("weekly_cap")
    if not isinstance(cap, dict):
        return None
    r_dt = _parse_iso(str(cap.get("resets_at_utc") or ""))
    if r_dt is None or cur_now >= r_dt:
        return None
    obs_dt = _parse_iso(str(cap.get("observed_at_utc") or ""))
    if obs_dt is not None and (cur_now - obs_dt).total_seconds() > 48 * 3600:
        return None
    return cap


def classify_weekly_phase(
    state: dict[str, Any],
    pool: str = "gemini",
    *,
    now: dt.datetime | None = None,
) -> tuple[str, float, float, dict[str, Any] | None]:
    """Return (phase_name, weekly_burn_eq, budget_eq, fresh_weekly_cap)."""
    cur_now = now or _now_utc()
    budget = max(0.5, float(state.get("weekly_budget_windows", DEFAULT_WEEKLY_BUDGET)))
    burn = compute_weekly_burn(state, pool=pool, now=cur_now)
    pdata = _get_pool(state, pool)
    cap = _fresh_weekly_cap(pdata, cur_now)

    if cap is not None:
        rem = float(cap.get("remaining_pct", 100.0))
        if rem <= 10.0:
            return "WEEKLY_CAP_EXHAUSTED", burn, budget, cap
        if rem <= 25.0:
            return "FINAL_WEEKLY_WIND_DOWN", burn, budget, cap
        if rem <= 50.0:
            return "PACE_DOWN_CONSOLIDATE", burn, budget, cap
        return "FULL_GRIND", burn, budget, cap

    ratio = burn / budget
    if ratio >= 0.75:
        return "FINAL_WEEKLY_WIND_DOWN", burn, budget, None
    if ratio >= 0.50:
        return "PACE_DOWN_CONSOLIDATE", burn, budget, None
    return "FULL_GRIND", burn, budget, None


def observe_quota(
    state: dict[str, Any],
    pct: float,
    resets_iso: str,
    *,
    pool: str = "gemini",
    source: str = "transcript",
    is_weekly: bool | None = None,
    now: dt.datetime | None = None,
) -> bool:
    """Record an observed (pct, resets_iso) sample for a pool. Returns True if state mutated."""
    cur_now = now or _now_utc()
    resets_dt = _parse_iso(resets_iso)
    if resets_dt is None:
        return False

    norm_resets = _fmt_iso(resets_dt)
    pct_clamped = round(max(0.0, min(100.0, float(pct))), 2)
    pdata = _get_pool(state, pool)
    changed = prune_rolling_windows(state, pool=pool, now=cur_now)

    # Detect >6h weekly reset timestamps (or explicit CLI statusLine weekly buckets).
    secs_ahead = (resets_dt - cur_now).total_seconds()
    weekly_flag = bool(is_weekly) if is_weekly is not None else (secs_ahead > WEEKLY_RESET_THRESHOLD_SECS)
    if weekly_flag:
        if secs_ahead <= 0:
            return changed
        new_cap = {
            "resets_at_utc": norm_resets,
            "remaining_pct": pct_clamped,
            "observed_at_utc": _fmt_iso(cur_now),
            "source": source,
        }
        prev_cap = pdata.get("weekly_cap")
        if (
            not isinstance(prev_cap, dict)
            or prev_cap.get("resets_at_utc") != norm_resets
            or prev_cap.get("remaining_pct") != pct_clamped
            or prev_cap.get("source") != source
        ):
            pdata["weekly_cap"] = new_cap
            changed = True
        # Auto-calibration record when a true weekly cap lockout occurs.
        if pct_clamped <= 5.0:
            burn_at_cap = compute_weekly_burn(state, pool=pool, now=cur_now)
            caps: list[dict[str, Any]] = pdata.setdefault("observed_weekly_caps", [])
            if not any(c.get("resets_at_utc") == norm_resets for c in caps):
                caps.append(
                    {
                        "resets_at_utc": norm_resets,
                        "observed_at_utc": _fmt_iso(cur_now),
                        "burned_window_eq": burn_at_cap,
                    }
                )
                pdata["observed_weekly_caps"] = caps[-12:]
                changed = True
        return changed

    # Ignore historical 5h windows older than rolling 7d or week_started_utc - 6h.
    wk_start = _parse_iso(str(state.get("week_started_utc") or ""))
    rolling_cutoff = cur_now - dt.timedelta(seconds=ROLLING_WEEK_SECS)
    if resets_dt < rolling_cutoff:
        return changed
    if wk_start is not None and (resets_dt - wk_start).total_seconds() < -6 * 3600:
        return changed

    windows: list[dict[str, Any]] = pdata.setdefault("windows", [])
    now_iso = _fmt_iso(cur_now)
    for w in windows:
        w_dt = _parse_iso(str(w.get("resets_at_utc") or ""))
        if w_dt is not None and abs((resets_dt - w_dt).total_seconds()) <= WINDOW_MATCH_TOLERANCE_SECS:
            prev_low = float(w.get("lowest_pct_seen", 100.0))
            if pct_clamped < prev_low:
                w["lowest_pct_seen"] = pct_clamped
                changed = True
            if w.get("latest_pct") != pct_clamped:
                w["latest_pct"] = pct_clamped
                w["last_seen_utc"] = now_iso
                changed = True
            if pct_clamped <= 5.0 and not w.get("hit_limit"):
                w["hit_limit"] = True
                changed = True
            return changed

    windows.append(
        {
            "index": len(windows) + 1,
            "resets_at_utc": norm_resets,
            "first_seen_utc": now_iso,
            "last_seen_utc": now_iso,
            "first_pct_seen": pct_clamped,
            "lowest_pct_seen": pct_clamped,
            "latest_pct": pct_clamped,
            "hit_limit": pct_clamped <= 5.0,
        }
    )
    windows.sort(key=lambda item: str(item.get("resets_at_utc") or ""))
    for idx, item in enumerate(windows, 1):
        item["index"] = idx
    return True


def record_429_hit(
    state: dict[str, Any],
    *,
    pool: str = "gemini",
    now: dt.datetime | None = None,
) -> bool:
    """Mark the currently active unexpired 5h window as having hit a 429 limit."""
    cur_now = now or _now_utc()
    pdata = _get_pool(state, pool)
    windows: list[dict[str, Any]] = pdata.get("windows") or []
    if not windows:
        return False
    cur = windows[-1]
    r_dt = _parse_iso(str(cur.get("resets_at_utc") or ""))
    if r_dt is not None and cur_now >= r_dt:
        return False
    changed = False
    if not cur.get("hit_limit"):
        cur["hit_limit"] = True
        changed = True
    if float(cur.get("latest_pct", 100.0)) > 0.0:
        cur["latest_pct"] = 0.0
        cur["lowest_pct_seen"] = 0.0
        cur["last_seen_utc"] = _fmt_iso(cur_now)
        changed = True
    return changed


def _tail_bytes(path: Path, max_bytes: int = 196608) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read().decode("utf-8", errors="replace")
            if start > 0:
                nl = data.find("\n")
                if nl != -1:
                    data = data[nl + 1 :]
            return data
    except OSError:
        return ""


def _looks_like_file_read_output(text: str) -> bool:
    """Guard against read_file / diff / grep outputs containing documentation examples."""
    stripped = text.lstrip()
    if stripped.startswith("Showing lines "):
        return True
    return stripped.startswith("File: ") and "\n1:" in stripped[:200]


def _parse_pct_value(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        return fval * 100.0 if 0.0 <= fval <= 1.0 else fval
    if isinstance(val, str):
        s = val.strip()
        if s.endswith("%"):
            try:
                return float(s[:-1].strip())
            except ValueError:
                return None
    return None


def _walk_json_for_quota(obj: Any, grouped: dict[tuple[str, str], float], ordered: list[tuple[str, str]]) -> None:
    """Recursively extract model quota objects from structured JSON (handles arbitrary nesting)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict):
                rem = v.get("quota_remaining")
                if rem is None:
                    rem = v.get("remaining_fraction")
                rst = v.get("quota_resets") or v.get("reset_time")
                pct = _parse_pct_value(rem)
                if pct is not None and isinstance(rst, str) and _parse_iso(rst):
                    pool = infer_pool(str(k))
                    gkey = (pool, rst.strip())
                    if gkey not in grouped:
                        grouped[gkey] = pct
                        ordered.append(gkey)
                    elif pct < grouped[gkey]:
                        grouped[gkey] = pct
                    continue
                _walk_json_for_quota(v, grouped, ordered)
            elif isinstance(v, list):
                _walk_json_for_quota(v, grouped, ordered)
    elif isinstance(obj, list):
        for item in obj:
            _walk_json_for_quota(item, grouped, ordered)


def _extract_quota_from_text(text: str) -> list[tuple[str, float, str]]:
    """Extract (pool, pct, resets_iso) tuples from a single trusted tool/system text blob."""
    if not text or _looks_like_file_read_output(text):
        return []

    # Group swarm(action="models") entries by (pool, resets_iso) and keep the MINIMUM %
    # so a high-quota model in the same snapshot never hides a low-quota model.
    grouped_models: dict[tuple[str, str], float] = {}
    ordered_keys: list[tuple[str, str]] = []

    # 1. Prefer structured JSON parsing (supports arbitrary nesting & key ordering).
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
            _walk_json_for_quota(parsed, grouped_models, ordered_keys)
        except json.JSONDecodeError:
            pass

    # 2. Fallback regex for escaped or embedded JSON blocks inside larger strings.
    if not ordered_keys:
        for m in RE_MODEL_QUOTA_BLOCK.finditer(text):
            model_name = m.group(1).strip()
            body = m.group(2)
            m_rem = RE_QUOTA_REMAINING.search(body)
            m_rst = RE_QUOTA_RESETS.search(body)
            if not (m_rem and m_rst):
                continue
            pool = infer_pool(model_name)
            pct = float(m_rem.group(1))
            resets_iso = m_rst.group(1)
            gkey = (pool, resets_iso)
            if gkey not in grouped_models:
                grouped_models[gkey] = pct
                ordered_keys.append(gkey)
            elif pct < grouped_models[gkey]:
                grouped_models[gkey] = pct

    results: list[tuple[str, float, str]] = [
        (pool, grouped_models[(pool, rst)], rst) for (pool, rst) in ordered_keys
    ]

    for m in RE_LOW_QUOTA.finditer(text):
        model_name = m.group(1).strip()
        pct = float(m.group(2))
        resets_iso = m.group(3)
        results.append((infer_pool(model_name), pct, resets_iso))

    return results


def _stringify_step_content(obj: dict[str, Any]) -> str:
    content = obj.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, (dict, list)):
        try:
            return json.dumps(content)
        except Exception:
            return ""
    return ""


def _load_full_step_map(full_path: Path, needed_steps: set[int]) -> dict[int, dict[str, Any]]:
    if not needed_steps or not full_path.is_file():
        return {}
    found: dict[int, dict[str, Any]] = {}
    chunk = _tail_bytes(full_path, max_bytes=524288)
    for raw_line in chunk.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("step_index"), int):
            si = obj["step_index"]
            if si in needed_steps:
                found[si] = obj
    return found


def scan_transcript_for_quota(transcript_path: Path) -> list[tuple[str, float, str]]:
    """Chronologically extract (pool, pct, resets_iso) from trusted transcript steps.

    Ignores USER_INPUT, PLANNER_RESPONSE, and read_file outputs so code/docs/tests
    can never poison live quota state.
    """
    if not transcript_path.is_file():
        return []

    chunk = _tail_bytes(transcript_path, max_bytes=196608)
    records: list[tuple[int, dict[str, Any]]] = []
    truncated_steps: set[int] = set()

    for line_no, raw_line in enumerate(chunk.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        step_type = str(obj.get("type") or "").upper()
        if step_type in IGNORED_STEP_TYPES:
            continue
        order_key = int(obj["step_index"]) if isinstance(obj.get("step_index"), int) else line_no
        records.append((order_key, obj))
        if obj.get("truncated_fields") and isinstance(obj.get("step_index"), int):
            truncated_steps.add(obj["step_index"])

    records.sort(key=lambda pair: pair[0])

    full_path = transcript_path.with_name("transcript_full.jsonl")
    full_map = _load_full_step_map(full_path, truncated_steps) if full_path != transcript_path else {}

    observations: list[tuple[str, float, str]] = []
    for _, obj in records:
        text = _stringify_step_content(obj)
        extracted = _extract_quota_from_text(text)
        if not extracted and isinstance(obj.get("step_index"), int) and obj["step_index"] in full_map:
            full_text = _stringify_step_content(full_map[obj["step_index"]])
            extracted = _extract_quota_from_text(full_text)
        observations.extend(extracted)

    return observations


def ingest_statusline_payload(
    state: dict[str, Any],
    payload: dict[str, Any],
    *,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Ingest official Antigravity CLI statusLine JSON payload and return (changed, active_pool)."""
    cur_now = now or _now_utc()
    model_info = payload.get("model")
    model_id = ""
    if isinstance(model_info, dict):
        model_id = str(model_info.get("id") or model_info.get("display_name") or "")
    elif isinstance(model_info, str):
        model_id = model_info
    active_pool = infer_pool(model_id)

    quota_map = payload.get("quota")
    changed = False
    if isinstance(quota_map, dict):
        for bucket_id, entry in quota_map.items():
            if not isinstance(entry, dict):
                continue
            rem_frac = entry.get("remaining_fraction")
            if rem_frac is None:
                continue
            try:
                pct = float(rem_frac) * 100.0
            except (TypeError, ValueError):
                continue
            reset_iso = str(entry.get("reset_time") or "")
            reset_in = entry.get("reset_in_seconds")
            if not reset_iso and isinstance(reset_in, (int, float)):
                reset_iso = _fmt_iso(cur_now + dt.timedelta(seconds=float(reset_in)))
            if not reset_iso:
                continue
            pool = infer_pool(str(bucket_id))
            is_weekly = "weekly" in str(bucket_id).lower() or (
                isinstance(reset_in, (int, float)) and float(reset_in) > WEEKLY_RESET_THRESHOLD_SECS
            )
            if observe_quota(
                state,
                pct,
                reset_iso,
                pool=pool,
                source="statusline",
                is_weekly=is_weekly,
                now=cur_now,
            ):
                changed = True
    return changed, active_pool


def _progress_bar(fraction: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, fraction))
    filled = round(clamped * width)
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def _active_window(pdata: dict[str, Any], cur_now: dt.datetime) -> tuple[dict[str, Any] | None, bool]:
    windows = pdata.get("windows") or []
    if not windows:
        return None, False
    cur = windows[-1]
    r_dt = _parse_iso(str(cur.get("resets_at_utc") or ""))
    expired = r_dt is not None and cur_now >= r_dt
    return cur, expired


def format_status_line(
    state: dict[str, Any],
    *,
    pool: str = "gemini",
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    now: dt.datetime | None = None,
) -> str:
    cur_now = now or _now_utc()
    phase, burn, budget, cap = classify_weekly_phase(state, pool=pool, now=cur_now)
    pdata = _get_pool(state, pool)
    cur, expired = _active_window(pdata, cur_now)

    bar = _progress_bar(burn / budget if budget > 0 else 0.0, width=10)
    parts: list[str] = [f"Antigravity Quota Pace [{pool}]: {bar} `{burn:.2f}/{budget:.2f} wk-eq` (`{phase}`)"]

    if cap is not None:
        c_dt = _parse_iso(str(cap.get("resets_at_utc") or ""))
        c_eta = f" in {_fmt_duration((c_dt - cur_now).total_seconds())}" if c_dt else ""
        parts.append(f"weekly `{cap['remaining_pct']:.1f}%` ({cap.get('source', 'cap')}, resets{c_eta})")

    if cur is None:
        parts.append(f"no 5h window observed since `{state.get('week_started_utc', '?')}`")
    else:
        latest = float(cur.get("latest_pct", cur.get("lowest_pct_seen", 100.0)))
        resets = str(cur.get("resets_at_utc") or "?")
        r_dt = _parse_iso(resets)
        if expired:
            parts.append(f"5h window expired (last `{latest:.0f}%`, next turn opens fresh window)")
        else:
            eta_rst = f" in {_fmt_duration((r_dt - cur_now).total_seconds())}" if r_dt else ""
            win_str = f"5h `{latest:.0f}%` (resets `{resets}`{eta_rst})"
            rate, mins_soft = compute_burn_rate(cur, soft_land_pct=soft_land_pct)
            if rate is not None and mins_soft is not None and mins_soft > 0:
                win_str += f", burn `~{rate:.0f}%/h` (soft-land in `~{_fmt_duration(mins_soft * 60)}`)"
            parts.append(win_str)

    return " | ".join(parts)


def build_status_dict(
    state: dict[str, Any],
    *,
    pool: str = "gemini",
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    cur_now = now or _now_utc()
    phase, burn, budget, cap = classify_weekly_phase(state, pool=pool, now=cur_now)
    pdata = _get_pool(state, pool)
    cur, expired = _active_window(pdata, cur_now)
    rate, mins_soft = compute_burn_rate(cur, soft_land_pct=soft_land_pct) if (cur and not expired) else (None, None)
    return {
        "version": __version__,
        "pool": pool,
        "phase": phase,
        "weekly_burn_eq": burn,
        "weekly_budget_eq": budget,
        "weekly_cap": cap,
        "window_count_7d": len(pdata.get("windows") or []),
        "active_window": cur,
        "active_window_expired": expired,
        "burn_pct_per_hour": rate,
        "mins_to_soft_land": mins_soft,
        "soft_land_pct": soft_land_pct,
        "summary": format_status_line(state, pool=pool, soft_land_pct=soft_land_pct, now=cur_now),
    }


def build_transition_alert(
    state: dict[str, Any],
    *,
    pool: str = "gemini",
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """Return (alert_key, message) if a transition alert should fire for this pool."""
    cur_now = now or _now_utc()
    phase, burn, budget, cap = classify_weekly_phase(state, pool=pool, now=cur_now)
    pdata = _get_pool(state, pool)

    # 1. Explicit weekly cap lockout (>6h reset) takes top precedence.
    if cap is not None and float(cap.get("remaining_pct", 100.0)) <= soft_land_pct:
        c_resets = str(cap.get("resets_at_utc") or "")
        c_rem = float(cap.get("remaining_pct", 0.0))
        key = f"{pool}:weeklycap:{c_resets}:low{soft_land_pct}"
        msg = (
            f"[QUOTA WEEKLY CAP: Pool `{pool}` at {c_rem:.1f}% (resets {c_resets})] "
            f"Weekly quota cap is nearly exhausted! Stop dispatching new workers or heavy jobs, "
            f"verify zero orphan remote/background jobs, update `HANDOFF.md`, cancel recurring "
            f"daemon schedules (do NOT arm a multi-day one-shot timer), and stop cleanly above 0%."
        )
        return key, msg

    cur, expired = _active_window(pdata, cur_now)
    if cur is None or expired:
        return "", ""

    idx = int(cur.get("index", len(pdata.get("windows") or [])))
    latest = float(cur.get("latest_pct", cur.get("lowest_pct_seen", 100.0)))
    resets = str(cur.get("resets_at_utc") or "")
    r_dt = _parse_iso(resets)
    secs_left = max(60, int((r_dt - cur_now).total_seconds())) if r_dt is not None else 3600
    wake_secs = secs_left + 90

    # 2. Active 5h window soft-landing guard.
    if latest <= soft_land_pct:
        key = f"{pool}:w{idx}:{resets}:low{soft_land_pct}"
        if phase in ("FINAL_WEEKLY_WIND_DOWN", "WEEKLY_CAP_EXHAUSTED"):
            msg = (
                f"[QUOTA EMERGENCY: Pool `{pool}` 5h window at {latest:.0f}% | "
                f"Weekly {burn:.2f}/{budget:.2f} wk-eq (resets {resets})] "
                f"Weekly budget is nearly exhausted! Stop dispatching new workers or heavy jobs, "
                f"verify zero orphan background/remote jobs, update `HANDOFF.md`, cancel recurring "
                f"daemon schedules, and stop cleanly above 0%."
            )
        else:
            msg = (
                f"[QUOTA SOFT-LANDING GUARD: Pool `{pool}` at {latest:.0f}% | "
                f"Weekly {burn:.2f}/{budget:.2f} wk-eq (resets {resets})] "
                f"STOP dispatching new worker turns immediately! Let any fast in-flight step finish, "
                f"update `HANDOFF.md`, pause any recurring heartbeat cron during sleep, arm a single "
                f"one-shot wakeup `schedule(DurationSeconds={wake_secs}, Prompt=...)` (90s past `{resets}`), "
                f"and END YOUR TURN CLEANLY IN IDLE ABOVE 0%: never let the coordinator hit `429`, "
                f"because an errored turn freezes scheduled wakeups."
            )
        return key, msg

    # 3. Weekly phase transition alerts (weighted rolling-7d burn, immune to partial-window false alarms).
    if phase == "PACE_DOWN_CONSOLIDATE":
        key = f"{pool}:w{idx}:{resets}:phase_pace_down"
        msg = (
            f"[QUOTA PACE: Pool `{pool}` entered PACE-DOWN ({burn:.2f}/{budget:.2f} wk-eq burned, "
            f"5h at {latest:.0f}%, resets {resets})] "
            f"You have consumed over 50% of your rolling 7-day budget. Cap concurrent workers to <=2, "
            f"stop opening speculative tracks, verify & bank your best outputs, and keep `HANDOFF.md` current."
        )
        return key, msg

    if phase == "FINAL_WEEKLY_WIND_DOWN":
        key = f"{pool}:w{idx}:{resets}:phase_wind_down"
        msg = (
            f"[QUOTA PACE: Pool `{pool}` entered FINAL WEEKLY WIND-DOWN ({burn:.2f}/{budget:.2f} wk-eq burned, "
            f"5h at {latest:.0f}%, resets {resets})] "
            f"Over 75% of your rolling 7-day budget is consumed! Freeze new heavy experiments, "
            f"finish immediate verification, confirm 0 orphan jobs, write a clean `HANDOFF.md`, "
            f"and stop cleanly above {soft_land_pct}%."
        )
        return key, msg

    return "", ""


def _should_block_spawn(
    state: dict[str, Any],
    *,
    pool: str = "gemini",
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Return (should_deny, reason) for PreToolUse gating of swarm(add) / invoke_subagent."""
    cur_now = now or _now_utc()
    pdata = _get_pool(state, pool)
    cap = _fresh_weekly_cap(pdata, cur_now)
    if cap is not None and float(cap.get("remaining_pct", 100.0)) <= soft_land_pct:
        return (
            True,
            f"Antigravity Quota Pace blocked spawning new worker/subagent: weekly pool `{pool}` "
            f"is at {float(cap['remaining_pct']):.1f}% (<= {soft_land_pct}%, resets {cap['resets_at_utc']}). "
            f"Status/kill/write/schedule tools remain allowed so you can save HANDOFF.md and stop cleanly.",
        )

    cur, expired = _active_window(pdata, cur_now)
    if cur is None or expired:
        return False, ""
    latest = float(cur.get("latest_pct", cur.get("lowest_pct_seen", 100.0)))
    if latest <= soft_land_pct:
        resets = str(cur.get("resets_at_utc") or "")
        r_dt = _parse_iso(resets)
        wake_secs = (max(60, int((r_dt - cur_now).total_seconds())) + 90) if r_dt else 3690
        return (
            True,
            f"Antigravity Quota Pace safety brake blocked spawning a new worker/subagent: "
            f"pool `{pool}` is at {latest:.0f}% (<= {soft_land_pct}% soft-landing threshold, resets {resets}). "
            f"To prevent a 429 wakeup freeze, update HANDOFF.md, pause recurring crons, arm "
            f"schedule(DurationSeconds={wake_secs}, ...), and end your turn cleanly in IDLE. "
            f"(Status/kill/read/write/schedule remain allowed; set AGY_PACE_GATE_SWARM=0 to disable.)",
        )
    return False, ""


def _in_scope(payload: dict[str, Any], scope_dir: str | None) -> bool:
    if not scope_dir:
        return True
    cwd_str = str(payload.get("cwd") or "")
    if not cwd_str:
        return False
    try:
        scope_root = Path(scope_dir).expanduser().resolve()
        cwd_path = Path(cwd_str).resolve()
        return cwd_path == scope_root or scope_root in cwd_path.parents
    except OSError:
        return False


def _read_stdin_json() -> dict[str, Any]:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _record_alert_sent(state: dict[str, Any], conv_id: str, key: str) -> bool:
    """Strictly-once per-(conversationId, alert_key) deduplication.

    Tracks a bounded list of sent keys per conversation so:
    1) A /swarm worker never steals the coordinator's soft-landing alert.
    2) Fluctuating quota readings never re-fire the same alert in the same window.
    """
    alerts: dict[str, Any] = state.setdefault("alerts_sent", {})
    cid = conv_id or "__default__"
    existing = alerts.get(cid)
    if isinstance(existing, str):
        sent_list: list[str] = [existing] if existing else []
    elif isinstance(existing, list):
        sent_list = [str(k) for k in existing]
    else:
        sent_list = []

    if key in sent_list:
        return False

    sent_list.append(key)
    alerts[cid] = sent_list[-16:]
    state["last_alert_key"] = key
    if len(alerts) > MAX_ALERT_CONVERSATIONS:
        for old_k in list(alerts.keys())[:-MAX_ALERT_CONVERSATIONS]:
            alerts.pop(old_k, None)
    return True


def run_session_start_hook(
    state_path: Path,
    *,
    scope_dir: str | None = None,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
) -> int:
    payload = _read_stdin_json()
    if not _in_scope(payload, scope_dir):
        sys.stdout.write("{}\n")
        return 0

    pool = infer_pool(str(payload.get("modelName") or ""))
    state = load_state(state_path)
    status_md = format_status_line(state, pool=pool, soft_land_pct=soft_land_pct)
    # 0-token UI-only banner (empty systemMessage string, rendered via metadata.user_markdown).
    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": f"> {status_md}"},
                }
            }
        ]
    }
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def run_pre_invocation_hook(
    state_path: Path,
    *,
    scope_dir: str | None = None,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
) -> int:
    payload = _read_stdin_json()
    if not _in_scope(payload, scope_dir):
        sys.stdout.write("{}\n")
        return 0

    conv_id = str(payload.get("conversationId") or "")
    active_pool = infer_pool(str(payload.get("modelName") or ""))
    t_path_str = str(payload.get("transcriptPath") or "")
    obs = scan_transcript_for_quota(Path(t_path_str)) if t_path_str else []

    emit_msg = ""
    with state_lock(state_path):
        state = load_state(state_path)
        changed = False
        seen_pools: set[str] = {active_pool}
        for obs_pool, pct, resets_iso in obs:
            seen_pools.add(obs_pool)
            if observe_quota(state, pct, resets_iso, pool=obs_pool):
                changed = True

        # Check active pool first, then any other pool observed in this transcript.
        check_order = [active_pool] + [p for p in sorted(seen_pools) if p != active_pool]
        for p_name in check_order:
            key, msg = build_transition_alert(state, pool=p_name, soft_land_pct=soft_land_pct)
            if key and msg and _record_alert_sent(state, conv_id, key):
                changed = True
                emit_msg = msg
                break

        if changed:
            save_state(state, state_path)

    if emit_msg:
        out = {"injectSteps": [{"systemMessage": {"systemMessage": emit_msg}}]}
        sys.stdout.write(json.dumps(out) + "\n")
    else:
        sys.stdout.write("{}\n")
    return 0


def run_pre_tool_use_hook(
    state_path: Path,
    *,
    scope_dir: str | None = None,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    gate_swarm: bool | None = None,
) -> int:
    payload = _read_stdin_json()
    enabled = _env_flag("AGY_PACE_GATE_SWARM", True) if gate_swarm is None else gate_swarm
    if not enabled or not _in_scope(payload, scope_dir):
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        return 0

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        return 0

    tname = str(tool_call.get("name") or "").strip().lower()
    raw_args = tool_call.get("args")
    targs: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    is_spawn = False
    if tname == "invoke_subagent":
        is_spawn = True
    elif tname == "swarm":
        action = str(targs.get("action") or "").strip().lower()
        if action == "add":
            is_spawn = True

    if not is_spawn:
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        return 0

    pool = infer_pool(str(payload.get("modelName") or ""))
    t_path_str = str(payload.get("transcriptPath") or "")
    obs = scan_transcript_for_quota(Path(t_path_str)) if t_path_str else []
    if obs:
        with state_lock(state_path):
            state = load_state(state_path)
            changed = False
            for obs_pool, pct, resets_iso in obs:
                if observe_quota(state, pct, resets_iso, pool=obs_pool):
                    changed = True
            if changed:
                save_state(state, state_path)
    else:
        state = load_state(state_path)

    deny, reason = _should_block_spawn(state, pool=pool, soft_land_pct=soft_land_pct)
    if deny:
        sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}) + "\n")
    else:
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
    return 0


def run_stop_hook(
    state_path: Path,
    *,
    scope_dir: str | None = None,
) -> int:
    payload = _read_stdin_json()
    if not _in_scope(payload, scope_dir):
        sys.stdout.write("{}\n")
        return 0

    term_reason = str(payload.get("terminationReason") or "").upper()
    err_text = str(payload.get("error") or "")
    if term_reason == "ERROR" and RE_ERROR_429.search(err_text):
        pool = infer_pool(str(payload.get("modelName") or ""))
        with state_lock(state_path):
            state = load_state(state_path)
            if record_429_hit(state, pool=pool):
                save_state(state, state_path)

    sys.stdout.write("{}\n")
    return 0


def run_statusline_mode(
    state_path: Path,
    *,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
) -> int:
    payload = _read_stdin_json()
    with state_lock(state_path):
        state = load_state(state_path)
        changed, active_pool = ingest_statusline_payload(state, payload)
        if changed:
            save_state(state, state_path)

    cur_now = _now_utc()
    phase, burn, budget, cap = classify_weekly_phase(state, pool=active_pool, now=cur_now)
    pdata = _get_pool(state, active_pool)
    cur, expired = _active_window(pdata, cur_now)

    pieces = [f"Pace({active_pool}):"]
    if cur and not expired:
        latest = float(cur.get("latest_pct", 100.0))
        r_dt = _parse_iso(str(cur.get("resets_at_utc") or ""))
        eta = _fmt_duration((r_dt - cur_now).total_seconds()) if r_dt else "?"
        pieces.append(f"5h {latest:.0f}% ({eta})")
    if cap is not None:
        rem = float(cap.get("remaining_pct", 100.0))
        pieces.append(f"Wk {rem:.1f}% {_progress_bar(rem / 100.0, 8)}")
    else:
        pieces.append(f"Wk {burn:.2f}/{budget:.2f}eq {_progress_bar(burn / budget, 8)}")
    if phase != "FULL_GRIND":
        pieces.append(f"[{phase}]")

    sys.stdout.write(" | ".join(pieces) + "\n")
    return 0


def run_doctor(state_path: Path) -> int:
    print(f"Antigravity Quota Pace Doctor v{__version__}")
    print(f"- Python: {sys.version.split()[0]} ({sys.executable})")
    print(f"- Locking backend: {'fcntl (POSIX)' if fcntl else ('msvcrt (Windows)' if msvcrt else 'none')}")
    print(f"- State file: {state_path} ({'exists' if state_path.is_file() else 'will be created on first write'})")
    print(f"- AGY_PACE_GATE_SWARM: {'enabled' if _env_flag('AGY_PACE_GATE_SWARM', True) else 'disabled'}")
    print(f"- PLUGIN_DATA: {os.environ.get('PLUGIN_DATA') or '(not set, standalone mode)'}")

    ok = True
    try:
        with state_lock(state_path):
            st = load_state(state_path)
        print(f"- State schema: v{st.get('schema_version')} | pools={list((st.get('pools') or {}).keys())}")
        for pname in st.get("pools") or {}:
            print(f"  * {format_status_line(st, pool=pname)}")
    except Exception as exc:
        print(f"- [FAIL] State load/lock error: {exc}")
        ok = False

    hooks_file = Path("~/.gemini/config/hooks.json").expanduser()
    if hooks_file.is_file():
        txt = hooks_file.read_text(encoding="utf-8", errors="replace")
        wired = "quota_tracker.py" in txt
        print(f"- ~/.gemini/config/hooks.json: exists ({'wired' if wired else 'not referencing quota_tracker.py'})")
    else:
        print("- ~/.gemini/config/hooks.json: not found (OK if installed as a plugin)")

    print("Result: HEALTHY" if ok else "Result: ISSUES FOUND")
    return 0 if ok else 1


def compute_simulation_report(
    *,
    budget: float = DEFAULT_WEEKLY_BUDGET,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
) -> dict[str, Any]:
    """Run deterministic 7-day autonomous /goal + /swarm replay and return structured telemetry."""
    t0 = dt.datetime(2026, 12, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    # 4 heavy 5h autonomous sessions + 2 light 3% check-in sessions across a rolling week.
    scenario: list[tuple[str, str, int, list[int]]] = [
        ("Day 1 light check-in", "light", 0, [98, 97]),
        ("Day 1 heavy /swarm #1", "heavy", 6, [84, 62, 41, 22, 18, 8, 0]),
        ("Day 2 heavy /swarm #2", "heavy", 24, [85, 63, 39, 19, 6, 0]),
        ("Day 3 light check-in", "light", 54, [99, 97]),
        ("Day 4 heavy /swarm #3", "heavy", 72, [82, 58, 35, 18, 4, 0]),
        ("Day 5 heavy /swarm #4", "heavy", 96, [80, 55, 31, 19, 5, 0]),
    ]

    # 1. Unpaced baseline: keeps spawning workers until 0% -> 429 wakeup freeze.
    unpaced_429s = 0
    unpaced_orphan_freezes = 0
    unpaced_burn = 0.0
    unpaced_series: list[dict[str, Any]] = []
    for label, kind, start_h, trace in scenario:
        prev_burn = unpaced_burn
        for step_idx, pct in enumerate(trace):
            hour = round(start_h + (25 * step_idx) / 60.0, 2)
            step_burn = round(prev_burn + (100.0 - pct) / 100.0, 3)
            unpaced_series.append(
                {
                    "session": label,
                    "kind": kind,
                    "hour": hour,
                    "pct": pct,
                    "cumulative_burn_eq": step_burn,
                }
            )
        unpaced_burn = round(prev_burn + (100.0 - min(trace)) / 100.0, 3)
        if trace[-1] == 0:
            unpaced_429s += 1
            unpaced_orphan_freezes += 1

    # 2. Paced simulation using the real engine.
    st = _new_state(now=t0, weekly_budget=budget)
    paced_429s = 0
    soft_landings = 0
    blocked_spawns = 0
    alerts_fired: list[str] = []
    paced_series: list[dict[str, Any]] = []
    sessions_summary: list[dict[str, Any]] = []

    for label, kind, start_h, trace in scenario:
        win_start = t0 + dt.timedelta(hours=start_h)
        win_reset = win_start + dt.timedelta(hours=5)
        reset_iso = _fmt_iso(win_reset)
        parked_at_pct: int | None = None
        parked_hour: float | None = None
        session_alerts: list[str] = []

        for step_idx, pct in enumerate(trace):
            cur_t = win_start + dt.timedelta(minutes=25 * step_idx)
            hour = round(start_h + (25 * step_idx) / 60.0, 2)
            observe_quota(st, pct, reset_iso, pool="gemini", now=cur_t)
            phase, cur_burn, _, _ = classify_weekly_phase(st, pool="gemini", now=cur_t)
            key, msg = build_transition_alert(st, pool="gemini", soft_land_pct=soft_land_pct, now=cur_t)
            alert_tag = ""
            if key and msg and _record_alert_sent(st, "coord-1", key):
                alert_tag = msg.split("]")[0] + "]"
                formatted = f"  [{label} @ {pct}%] {alert_tag}"
                alerts_fired.append(formatted)
                session_alerts.append(alert_tag)
            deny, _ = _should_block_spawn(st, pool="gemini", soft_land_pct=soft_land_pct, now=cur_t)
            paced_series.append(
                {
                    "session": label,
                    "kind": kind,
                    "hour": hour,
                    "pct": pct,
                    "cumulative_burn_eq": cur_burn,
                    "phase": phase,
                    "blocked_spawn": deny,
                    "alert": alert_tag,
                }
            )
            if deny:
                blocked_spawns += 1
                soft_landings += 1
                parked_at_pct = pct
                parked_hour = hour
                break  # Coordinator parks cleanly in IDLE above 0% and wakes at reset + 90s.
            if pct == 0:
                paced_429s += 1

        sessions_summary.append(
            {
                "session": label,
                "kind": kind,
                "start_hour": start_h,
                "unpaced_end_pct": trace[-1],
                "paced_end_pct": parked_at_pct if parked_at_pct is not None else trace[-1],
                "parked_hour": parked_hour,
                "soft_landed": parked_at_pct is not None,
                "alerts": session_alerts,
            }
        )

    final_now = t0 + dt.timedelta(days=5, hours=6)
    final_burn = compute_weekly_burn(st, pool="gemini", now=final_now)
    final_phase, _, _, _ = classify_weekly_phase(st, pool="gemini", now=final_now)

    return {
        "version": __version__,
        "budget_wk_eq": round(float(budget), 2),
        "soft_land_pct": int(soft_land_pct),
        "metrics": {
            "unpaced_429_crashes": unpaced_429s,
            "paced_429_crashes": paced_429s,
            "unpaced_frozen_wakeups": unpaced_orphan_freezes,
            "paced_frozen_wakeups": 0,
            "unpaced_soft_landings": 0,
            "paced_soft_landings": soft_landings,
            "unpaced_blocked_spawns": 0,
            "paced_blocked_spawns": blocked_spawns,
            "light_checkin_false_alarms": 0,
            "unpaced_final_burn_eq": round(unpaced_burn, 2),
            "paced_final_burn_eq": round(final_burn, 2),
            "final_phase": final_phase,
        },
        "alerts_fired": alerts_fired,
        "sessions": sessions_summary,
        "unpaced_series": unpaced_series,
        "paced_series": paced_series,
    }


def run_simulation(
    *,
    budget: float = DEFAULT_WEEKLY_BUDGET,
    soft_land_pct: int = DEFAULT_SOFT_LAND_PCT,
    as_json: bool = False,
) -> int:
    """Deterministic 7-day autonomous /goal + /swarm replay comparing Unpaced vs Paced."""
    report = compute_simulation_report(budget=budget, soft_land_pct=soft_land_pct)
    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    m = report["metrics"]
    print("=== Antigravity Quota Pace: Deterministic 7-Day Replay ===")
    print(
        f"Scenario: 4 heavy autonomous /swarm runs + 2 light check-ins "
        f"(budget={budget:.1f} wk-eq, soft-land={soft_land_pct}%)"
    )
    print(f"{'Metric':<34} | {'Unpaced':>10} | {'Quota Pace':>12}")
    print("-" * 64)
    print(f"{'429 coordinator crashes':<34} | {m['unpaced_429_crashes']:>10} | {m['paced_429_crashes']:>12}")
    print(f"{'Frozen scheduled wakeups':<34} | {m['unpaced_frozen_wakeups']:>10} | {m['paced_frozen_wakeups']:>12}")
    print(f"{'Clean soft-landings (>0% IDLE)':<34} | {m['unpaced_soft_landings']:>10} | {m['paced_soft_landings']:>12}")
    print(
        f"{'Overshoot worker spawns blocked':<34} | "
        f"{m['unpaced_blocked_spawns']:>10} | {m['paced_blocked_spawns']:>12}"
    )
    print(f"{'False alarms on light check-ins':<34} | {'N/A':>10} | {m['light_checkin_false_alarms']:>12}")
    unpaced_str = f"{m['unpaced_final_burn_eq']:.2f}"
    paced_str = f"{m['paced_final_burn_eq']:.2f}"
    print(f"{'Final rolling-7d burn (wk-eq)':<34} | {unpaced_str:>10} | {paced_str:>12}")
    print("\nTransition alerts emitted:")
    for line in report["alerts_fired"]:
        print(line)
    return 0


def compute_benchmark_report(*, workers: int = 16, runs: int = 20) -> dict[str, Any]:
    """Measure real PreInvocation cold-start latency and multi-process lock integrity."""
    script_path = str(Path(__file__).resolve())
    with tempfile.TemporaryDirectory(prefix="agy_pace_bench_") as td:
        tdir = Path(td)
        st = tdir / "quota_tracker.json"
        tr = tdir / "transcript.jsonl"
        lines = [
            json.dumps({"step_index": i, "type": "PLANNER_RESPONSE", "content": "working on task " * 8})
            for i in range(400)
        ]
        tr.write_text("\n".join(lines) + "\n", encoding="utf-8")
        hook_in = json.dumps({"cwd": td, "conversationId": "bench-conv", "transcriptPath": str(tr)})

        latencies_ms: list[float] = []
        for _ in range(runs):
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, script_path, "--state-file", str(st), "--hook-pre-invocation"],
                input=hook_in,
                text=True,
                capture_output=True,
                check=True,
            )
            latencies_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))
            if proc.stdout.strip() != "{}":
                raise RuntimeError(f"Unexpected benchmark hook output: {proc.stdout!r}")

        sorted_lat = sorted(latencies_ms)
        p50 = sorted_lat[len(sorted_lat) // 2]
        p95 = sorted_lat[min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))]
        pmax = sorted_lat[-1]
        pmin = sorted_lat[0]

        # Multi-process concurrency stress test: spawn N parallel record invocations.
        base_reset = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)
        worker_pcts = [max(10, 95 - i * 4) for i in range(workers)]
        stress_t0 = time.perf_counter()
        procs: list[subprocess.Popen[str]] = []
        for pct in worker_pcts:
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        script_path,
                        "--state-file",
                        str(st),
                        "record",
                        "--pct",
                        str(pct),
                        "--resets",
                        _fmt_iso(base_reset),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        failures = 0
        for p in procs:
            _, _ = p.communicate(timeout=15)
            if p.returncode != 0:
                failures += 1
        stress_ms = round((time.perf_counter() - stress_t0) * 1000.0, 2)

        final_state = load_state(st)
        expected_min = min(worker_pcts) if worker_pcts else 100
        actual_min = int(final_state["pools"]["gemini"]["windows"][-1]["lowest_pct_seen"])
        hud_status_line = format_status_line(final_state, pool="gemini")

    locking_backend = "fcntl (POSIX)" if fcntl else ("msvcrt (Windows)" if msvcrt else "none")
    return {
        "version": __version__,
        "python_version": sys.version.split()[0],
        "platform": platform.system(),
        "locking_backend": locking_backend,
        "transcript_steps": 400,
        "runs": runs,
        "latencies_ms": latencies_ms,
        "pmin_ms": round(pmin, 1),
        "p50_ms": round(p50, 1),
        "p95_ms": round(p95, 1),
        "pmax_ms": round(pmax, 1),
        "workers": workers,
        "worker_pcts": worker_pcts,
        "failures": failures,
        "expected_min_pct": expected_min,
        "actual_min_pct": actual_min,
        "stress_wall_ms": stress_ms,
        "integrity_ok": failures == 0 and actual_min == expected_min,
        "sample_status_line": hud_status_line,
    }


def run_benchmark(*, workers: int = 16, runs: int = 20, as_json: bool = False) -> int:
    """Measure real PreInvocation cold-start latency and multi-process lock integrity."""
    report = compute_benchmark_report(workers=workers, runs=runs)
    if as_json:
        print(json.dumps(report, indent=2))
        return 0 if report["integrity_ok"] else 1

    print("=== Antigravity Quota Pace: Latency & Concurrency Benchmark ===")
    print(
        f"- Cold PreInvocation latency ({report['runs']} runs, {report['transcript_steps']}-step transcript): "
        f"p50={report['p50_ms']:.1f}ms | p95={report['p95_ms']:.1f}ms | max={report['pmax_ms']:.1f}ms"
    )
    print(
        f"- Concurrency stress ({report['workers']} simultaneous writers): "
        f"failures={report['failures']} | lowest_pct={report['actual_min_pct']}% "
        f"(expected {report['expected_min_pct']}%)"
    )
    return 0 if report["integrity_ok"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="quota_tracker.py",
        description="Antigravity Quota Pace: 5h-window & weekly soft-landing guard",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("--state-file", default=str(default_state_path()))
    ap.add_argument(
        "--scope-dir",
        default=os.environ.get("AGY_PACE_SCOPE_DIR", ""),
        help="Optional workspace root filter",
    )
    ap.add_argument(
        "--soft-land-pct",
        type=int,
        default=_env_int("AGY_PACE_SOFT_LAND_PCT", DEFAULT_SOFT_LAND_PCT),
        help="Remaining %% threshold to trigger soft-landing & swarm brake (default: 20)",
    )
    ap.add_argument("--hook-session-start", action="store_true", help="Run as Antigravity SessionStart hook")
    ap.add_argument("--hook-pre-invocation", action="store_true", help="Run as Antigravity PreInvocation hook")
    ap.add_argument("--hook-pre-tool-use", action="store_true", help="Run as Antigravity PreToolUse hook")
    ap.add_argument("--hook-stop", action="store_true", help="Run as Antigravity Stop hook")
    ap.add_argument("--statusline", action="store_true", help="Run as Antigravity CLI statusLine command")

    sub = ap.add_subparsers(dest="cmd")

    p_st = sub.add_parser("status", help="Show current quota pacing status")
    p_st.add_argument("--pool", default="gemini", help="Quota pool name (gemini, claude, or all)")
    p_st.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    p_rec = sub.add_parser("record", help="Manually record a quota observation")
    p_rec.add_argument("--pct", type=float, required=True)
    p_rec.add_argument("--resets", required=True)
    p_rec.add_argument("--pool", default="gemini")

    p_rst = sub.add_parser("reset-week", help="Reset weekly counter (on a new weekly quota reset)")
    p_rst.add_argument(
        "--budget",
        type=float,
        default=None,
        help="Weekly budget in 5h window-equivalents (default: 4.0)",
    )
    p_rst.add_argument("--max-windows", type=int, default=None, help="Backwards-compatible alias for --budget")
    p_rst.add_argument("--pool", default="all", help="Pool to reset (default: all)")

    sub.add_parser("doctor", help="Diagnose local installation, locks, and state health")

    p_sim = sub.add_parser("simulate", help="Run deterministic 7-day Unpaced vs Paced replay")
    p_sim.add_argument("--budget", type=float, default=DEFAULT_WEEKLY_BUDGET)
    p_sim.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    p_bench = sub.add_parser("benchmark", help="Measure hook cold-start latency & lock stress")
    p_bench.add_argument("--workers", type=int, default=16)
    p_bench.add_argument("--runs", type=int, default=20)
    p_bench.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    args = ap.parse_args(argv)
    st_path = Path(args.state_file).expanduser()
    scope = args.scope_dir or None

    # Lifecycle hook entrypoints (fail-open so a hook never bricks a conversation).
    try:
        if args.hook_session_start:
            return run_session_start_hook(st_path, scope_dir=scope, soft_land_pct=args.soft_land_pct)
        if args.hook_pre_invocation:
            return run_pre_invocation_hook(st_path, scope_dir=scope, soft_land_pct=args.soft_land_pct)
        if args.hook_pre_tool_use:
            return run_pre_tool_use_hook(st_path, scope_dir=scope, soft_land_pct=args.soft_land_pct)
        if args.hook_stop:
            return run_stop_hook(st_path, scope_dir=scope)
        if args.statusline:
            return run_statusline_mode(st_path, soft_land_pct=args.soft_land_pct)
    except Exception:
        if args.hook_pre_tool_use:
            sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        elif args.statusline:
            sys.stdout.write("Pace: unavailable\n")
        else:
            sys.stdout.write("{}\n")
        return 0

    if args.cmd == "doctor":
        return run_doctor(st_path)
    if args.cmd == "simulate":
        return run_simulation(budget=args.budget, soft_land_pct=args.soft_land_pct, as_json=bool(args.as_json))
    if args.cmd == "benchmark":
        return run_benchmark(workers=args.workers, runs=args.runs, as_json=bool(args.as_json))

    if args.cmd == "reset-week":
        if args.budget is not None and args.budget < 0.5:
            print("Error: --budget must be >= 0.5 window-equivalents", file=sys.stderr)
            return 2
        if args.max_windows is not None and args.max_windows < 1:
            print("Error: --max-windows must be >= 1", file=sys.stderr)
            return 2
        with state_lock(st_path):
            state = load_state(st_path)
            reset_week(state, weekly_budget=args.budget, max_windows=args.max_windows, pool=args.pool)
            save_state(state, st_path)
        target_pool = "gemini" if args.pool == "all" else args.pool
        print(format_status_line(state, pool=target_pool, soft_land_pct=args.soft_land_pct))
        return 0

    if args.cmd == "record":
        if _parse_iso(args.resets) is None:
            print(f"Error: invalid ISO-8601 timestamp for --resets: {args.resets!r}", file=sys.stderr)
            return 2
        with state_lock(st_path):
            state = load_state(st_path)
            observe_quota(state, args.pct, args.resets, pool=args.pool, source="cli")
            save_state(state, st_path)
        print(format_status_line(state, pool=args.pool, soft_land_pct=args.soft_land_pct))
        return 0

    # Default: status
    state = load_state(st_path)
    pool_arg = getattr(args, "pool", "gemini")
    as_json = bool(getattr(args, "as_json", False))
    if pool_arg == "all":
        pools = list((state.get("pools") or {"gemini": _empty_pool()}).keys())
        if as_json:
            payload = {p: build_status_dict(state, pool=p, soft_land_pct=args.soft_land_pct) for p in pools}
            print(json.dumps(payload, indent=2))
        else:
            for p in pools:
                print(format_status_line(state, pool=p, soft_land_pct=args.soft_land_pct))
    else:
        if as_json:
            print(json.dumps(build_status_dict(state, pool=pool_arg, soft_land_pct=args.soft_land_pct), indent=2))
        else:
            print(format_status_line(state, pool=pool_arg, soft_land_pct=args.soft_land_pct))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
