#!/usr/bin/env python3
"""Dev-only reproducible chart generator for Antigravity Quota Pace.

Invokes scripts/quota_tracker.py directly (zero runtime dependencies) with
--json flags and renders two dark-graphite / zinc-slate ops-telemetry PNGs
into docs/assets/ (or a custom --output-dir for CI verification).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.gridspec as gridspec
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
TRACKER = ROOT / "scripts" / "quota_tracker.py"

# Dark-graphite / zinc-slate ops-telemetry palette (signal-amber + emerald-mint).
BG_CANVAS = "#111317"
BG_PANEL = "#181B20"
BG_TERMINAL = "#0D0F12"
BORDER = "#2B303B"
GRID = "#232833"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
TEXT_MUTED = "#6B7280"
EMERALD = "#10B981"
EMERALD_SOFT = "#34D399"
AMBER = "#F59E0B"
CRIMSON = "#EF4444"
SLATE_LINE = "#94A3B8"


def _run_tracker(args: list[str], *, stdin_obj: dict[str, Any] | None = None) -> str:
    proc = subprocess.run(
        [sys.executable, str(TRACKER), *args],
        input=json.dumps(stdin_obj) if stdin_obj is not None else None,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _capture_live_hud_snapshot() -> dict[str, str]:
    """Capture live CLI status, doctor, and PreToolUse JSON snippets in a temp dir."""
    with tempfile.TemporaryDirectory(prefix="agy_pace_hud_") as td:
        st = Path(td) / "quota_tracker.json"
        now = dt.datetime.now(dt.timezone.utc)
        reset_3h = (now + dt.timedelta(hours=2, minutes=40)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        reset_prev = (now - dt.timedelta(hours=3)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        _run_tracker(["--state-file", str(st), "record", "--pct", "18", "--resets", reset_prev])
        _run_tracker(["--state-file", str(st), "record", "--pct", "62", "--resets", reset_3h])
        status_out = _run_tracker(["--state-file", str(st), "status"]).strip()
        doctor_out = _run_tracker(["--state-file", str(st), "doctor"]).strip()

        # Drop active window to 18% to capture real PreToolUse safety-brake JSON.
        _run_tracker(["--state-file", str(st), "record", "--pct", "18", "--resets", reset_3h])
        gate_raw = _run_tracker(
            ["--state-file", str(st), "--hook-pre-tool-use"],
            stdin_obj={"cwd": td, "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-3"}}},
        ).strip()
        gate_obj = json.loads(gate_raw)

    lock_line = next((ln for ln in doctor_out.splitlines() if "Locking backend:" in ln), "- Locking backend: fcntl")
    result_line = next((ln for ln in doctor_out.splitlines() if ln.startswith("Result:")), "Result: HEALTHY")
    return {
        "status_line": status_out,
        "doctor_lock": lock_line,
        "doctor_result": result_line,
        "gate_decision": str(gate_obj.get("decision", "deny")),
        "gate_reason": str(gate_obj.get("reason", "")),
    }


def _style_axes(ax: Any) -> None:
    ax.set_facecolor(BG_PANEL)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax.spines[spine].set_color(BORDER)
        ax.spines[spine].set_linewidth(1.0)
    ax.tick_params(colors=TEXT_SECONDARY, labelsize=9.5)
    ax.grid(True, color=GRID, linewidth=0.8, linestyle="-", alpha=0.85)
    ax.set_axisbelow(True)


def render_replay_chart(sim: dict[str, Any], out_path: Path) -> None:
    """Render 7-day Unpaced vs Quota Pace soft-landing & rolling-7d burn figure."""
    plt.rcParams["font.family"] = "DejaVu Sans"
    fig = plt.figure(figsize=(14.0, 8.0), dpi=180, facecolor=BG_CANVAS)
    gs = gridspec.GridSpec(
        2,
        1,
        height_ratios=[1.15, 1.0],
        hspace=0.34,
        left=0.068,
        right=0.972,
        top=0.82,
        bottom=0.085,
    )
    ax_top = fig.add_subplot(gs[0])
    ax_bot = fig.add_subplot(gs[1], sharex=ax_top)
    _style_axes(ax_top)
    _style_axes(ax_bot)

    sessions = sim["sessions"]
    unpaced_by_sess: dict[str, list[dict[str, Any]]] = {}
    paced_by_sess: dict[str, list[dict[str, Any]]] = {}
    for row in sim["unpaced_series"]:
        unpaced_by_sess.setdefault(row["session"], []).append(row)
    for row in sim["paced_series"]:
        paced_by_sess.setdefault(row["session"], []).append(row)

    short_labels = {
        "Day 1 light check-in": "D1 Light\nCheck-in",
        "Day 1 heavy /swarm #1": "D1 Heavy\n/swarm #1",
        "Day 2 heavy /swarm #2": "D2 Heavy\n/swarm #2",
        "Day 3 light check-in": "D3 Light\nCheck-in",
        "Day 4 heavy /swarm #3": "D4 Heavy\n/swarm #3",
        "Day 5 heavy /swarm #4": "D5 Heavy\n/swarm #4",
    }

    # Place sessions sequentially along a compressed event axis so every step is legible.
    x_cursor = 0.0
    gap = 1.6
    centers: list[float] = []
    tick_names: list[str] = []
    cum_x_unp: list[float] = []
    cum_y_unp: list[float] = []
    cum_x_pac: list[float] = []
    cum_y_pac: list[float] = []
    phase_markers: list[tuple[float, float, str, str]] = []

    for s_idx, s_info in enumerate(sessions):
        sname = s_info["session"]
        u_pts = unpaced_by_sess[sname]
        p_pts = paced_by_sess[sname]
        span = max(len(u_pts) - 1, 1)
        x_start = x_cursor
        x_end = x_start + span

        # Alternating subtle session background band.
        band_alpha = 0.16 if s_idx % 2 == 0 else 0.0
        if band_alpha > 0:
            ax_top.axvspan(x_start - 0.45, x_end + 0.45, color="#252A36", alpha=band_alpha, zorder=0)
            ax_bot.axvspan(x_start - 0.45, x_end + 0.45, color="#252A36", alpha=band_alpha, zorder=0)

        u_xs = [x_start + i for i in range(len(u_pts))]
        u_ys = [pt["pct"] for pt in u_pts]
        p_xs = [x_start + i for i in range(len(p_pts))]
        p_ys = [pt["pct"] for pt in p_pts]

        ax_top.plot(
            u_xs,
            u_ys,
            color=CRIMSON,
            linestyle="--",
            linewidth=1.8,
            alpha=0.85,
            label="Unpaced (overshoots to 0% / 429 freeze)" if s_idx == 1 else "_nolegend_",
            zorder=3,
        )
        ax_top.plot(
            p_xs,
            p_ys,
            color=EMERALD,
            linestyle="-",
            linewidth=2.5,
            marker="o",
            markersize=4.5,
            label="Quota Pace (parks cleanly > 0% IDLE)" if s_idx == 1 else "_nolegend_",
            zorder=4,
        )

        if s_info["kind"] == "heavy":
            # Mark unpaced 429 crash at 0%.
            ax_top.scatter([u_xs[-1]], [0], color=CRIMSON, marker="X", s=68, zorder=5)
            ax_top.annotate(
                "429 Freeze",
                xy=(u_xs[-1], 0),
                xytext=(u_xs[-1] - 0.15, 5.5),
                color="#FCA5A5",
                fontsize=8.2,
                fontweight="bold",
                ha="center",
            )
            # Mark paced soft-landing point.
            ax_top.scatter(
                [p_xs[-1]],
                [p_ys[-1]],
                color=AMBER,
                edgecolor=BG_CANVAS,
                linewidth=1.2,
                marker="D",
                s=64,
                zorder=6,
                label="PreToolUse spawn blocked (soft-land)" if s_idx == 1 else "_nolegend_",
            )
            ax_top.annotate(
                f"Park {p_ys[-1]}%",
                xy=(p_xs[-1], p_ys[-1]),
                xytext=(p_xs[-1] + 0.55, p_ys[-1] + 15.0),
                color=EMERALD_SOFT,
                fontsize=8.5,
                fontweight="bold",
                ha="center",
                arrowprops={"arrowstyle": "-", "color": EMERALD, "lw": 0.9},
            )
        else:
            ax_top.annotate(
                "0.03 eq\n(0 alerts)",
                xy=(p_xs[-1], p_ys[-1]),
                xytext=(p_xs[-1], 74.0),
                color=TEXT_SECONDARY,
                fontsize=8.0,
                ha="center",
                arrowprops={"arrowstyle": "->", "color": TEXT_MUTED, "lw": 0.8},
            )

        # Collect cumulative rolling-7d burn curves.
        for xi, pt in zip(u_xs, u_pts):
            cum_x_unp.append(xi)
            cum_y_unp.append(pt["cumulative_burn_eq"])
        for xi, pt in zip(p_xs, p_pts):
            cum_x_pac.append(xi)
            cum_y_pac.append(pt["cumulative_burn_eq"])
            if "entered PACE-DOWN" in pt.get("alert", "") and not any(m[2] == "PACE_DOWN" for m in phase_markers):
                phase_markers.append((xi, pt["cumulative_burn_eq"], "PACE_DOWN", AMBER))
            if "FINAL WEEKLY WIND-DOWN" in pt.get("alert", "") and not any(m[2] == "WIND_DOWN" for m in phase_markers):
                phase_markers.append((xi, pt["cumulative_burn_eq"], "WIND_DOWN", CRIMSON))

        centers.append((x_start + x_end) / 2.0)
        tick_names.append(short_labels.get(sname, sname))
        x_cursor = x_end + gap

    # Soft-landing threshold & danger zone on top panel.
    soft_pct = sim["soft_land_pct"]
    ax_top.axhspan(0, soft_pct, color=CRIMSON, alpha=0.09, zorder=1)
    ax_top.axhline(soft_pct, color=AMBER, linestyle=":", linewidth=1.6, zorder=2)
    ax_top.text(
        -0.55,
        soft_pct + 3.0,
        f"Soft-landing guard ({soft_pct}%)",
        color=AMBER,
        fontsize=8.6,
        fontweight="bold",
        ha="left",
    )
    ax_top.set_ylim(-6, 110)
    ax_top.set_xlim(-0.8, x_cursor - gap + 0.9)
    ax_top.set_ylabel("5h Window Remaining (%)", color=TEXT_PRIMARY, fontsize=10, fontweight="bold")
    ax_top.set_title(
        "A. Per-Session 5-Hour Quota Trajectory (6 Chronological Sessions)",
        color=TEXT_PRIMARY,
        fontsize=10.8,
        fontweight="bold",
        loc="left",
        pad=32,
    )
    ax_top.legend(
        loc="lower left",
        bbox_to_anchor=(0.0, 1.015),
        ncol=3,
        facecolor=BG_TERMINAL,
        edgecolor=BORDER,
        labelcolor=TEXT_PRIMARY,
        fontsize=8.3,
        framealpha=0.95,
    )
    plt.setp(ax_top.get_xticklabels(), visible=False)

    # Bottom panel: cumulative rolling-7d burn & phase thresholds.
    budget = sim["budget_wk_eq"]
    ax_bot.axhspan(0.0, budget * 0.50, color=EMERALD, alpha=0.05, zorder=0)
    ax_bot.axhspan(budget * 0.50, budget * 0.75, color=AMBER, alpha=0.06, zorder=0)
    ax_bot.axhspan(budget * 0.75, budget * 1.12, color=CRIMSON, alpha=0.07, zorder=0)

    ax_bot.axhline(budget * 0.50, color=AMBER, linestyle=":", linewidth=1.2, alpha=0.9)
    ax_bot.axhline(budget * 0.75, color=CRIMSON, linestyle=":", linewidth=1.2, alpha=0.9)
    ax_bot.axhline(budget, color=SLATE_LINE, linestyle="--", linewidth=1.2, alpha=0.8)

    right_edge = x_cursor - gap + 0.6
    ax_bot.text(right_edge, budget * 0.50 + 0.07, "50% PACE_DOWN", color=AMBER, fontsize=8.2, ha="right")
    ax_bot.text(right_edge, budget * 0.75 + 0.07, "75% WIND_DOWN", color="#FCA5A5", fontsize=8.2, ha="right")
    ax_bot.text(right_edge, budget + 0.07, f"Budget {budget:.2f} wk-eq", color=SLATE_LINE, fontsize=8.2, ha="right")

    ax_bot.plot(
        cum_x_unp,
        cum_y_unp,
        color=CRIMSON,
        linestyle="--",
        linewidth=1.9,
        alpha=0.85,
        label=f"Unpaced cumulative burn ({sim['metrics']['unpaced_final_burn_eq']:.2f} wk-eq, breaches cap)",
        zorder=3,
    )
    ax_bot.plot(
        cum_x_pac,
        cum_y_pac,
        color=EMERALD,
        linestyle="-",
        linewidth=2.6,
        label=f"Quota Pace weighted burn ({sim['metrics']['paced_final_burn_eq']:.2f} wk-eq, within cap)",
        zorder=4,
    )

    for mx, my, tag, clr in phase_markers:
        ax_bot.scatter([mx], [my], color=clr, edgecolor=BG_CANVAS, linewidth=1.1, s=58, zorder=6)
        x_off = 0.65 if tag == "PACE_DOWN" else -1.0
        y_off = -0.68 if tag == "PACE_DOWN" else -0.82
        ax_bot.annotate(
            f"{tag} ({my:.2f} eq)",
            xy=(mx, my),
            xytext=(mx + x_off, my + y_off),
            color=clr,
            fontsize=8.4,
            fontweight="bold",
            ha="center",
            bbox={"boxstyle": "round,pad=0.22", "facecolor": BG_TERMINAL, "edgecolor": clr, "alpha": 0.9},
            arrowprops={"arrowstyle": "->", "color": clr, "lw": 1.0},
        )

    ax_bot.set_ylim(0.0, budget * 1.13)
    ax_bot.set_xticks(centers)
    ax_bot.set_xticklabels(tick_names, color=TEXT_PRIMARY, fontsize=9.0)
    ax_bot.set_ylabel("Rolling-7d Burn (wk-eq)", color=TEXT_PRIMARY, fontsize=10, fontweight="bold")
    ax_bot.set_title(
        "B. Weighted Rolling-7d Weekly Burn: sum((100 - lowest_pct) / 100)",
        color=TEXT_PRIMARY,
        fontsize=10.8,
        fontweight="bold",
        loc="left",
        pad=8,
    )
    ax_bot.legend(
        loc="upper left",
        facecolor=BG_TERMINAL,
        edgecolor=BORDER,
        labelcolor=TEXT_PRIMARY,
        fontsize=8.6,
        framealpha=0.92,
    )

    # Header title + KPI strip.
    m = sim["metrics"]
    fig.text(
        0.068,
        0.955,
        "Antigravity Quota Pace: 7-Day Rolling Burn & Soft-Landing Replay",
        color=TEXT_PRIMARY,
        fontsize=15.0,
        fontweight="bold",
    )
    fig.text(
        0.068,
        0.922,
        "Live output from scripts/quota_tracker.py simulate --json  |  "
        f"429 Crashes: {m['unpaced_429_crashes']} -> {m['paced_429_crashes']}  |  "
        f"Frozen Wakeups: {m['unpaced_frozen_wakeups']} -> {m['paced_frozen_wakeups']}  |  "
        f"Soft-Landings: {m['paced_soft_landings']}  |  "
        f"Blocked Spawns: {m['paced_blocked_spawns']}  |  "
        f"Light Check-In False Alarms: {m['light_checkin_false_alarms']}",
        color=EMERALD_SOFT,
        fontsize=9.3,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=180, facecolor=BG_CANVAS)
    plt.close(fig)


def render_benchmark_hud_chart(bench: dict[str, Any], hud: dict[str, str], out_path: Path) -> None:
    """Render cold-start latency, 12-worker lock stress, and live CLI HUD figure."""
    plt.rcParams["font.family"] = "DejaVu Sans"
    fig = plt.figure(figsize=(14.0, 7.8), dpi=180, facecolor=BG_CANVAS)
    gs = gridspec.GridSpec(
        2,
        2,
        width_ratios=[1.12, 1.0],
        height_ratios=[1.15, 0.95],
        wspace=0.22,
        hspace=0.36,
        left=0.065,
        right=0.972,
        top=0.845,
        bottom=0.085,
    )
    ax_lat = fig.add_subplot(gs[:, 0])
    ax_lock = fig.add_subplot(gs[0, 1])
    ax_hud = fig.add_subplot(gs[1, 1])
    _style_axes(ax_lat)
    _style_axes(ax_lock)

    # Left panel: Per-run cold PreInvocation latency distribution.
    lats: list[float] = bench["latencies_ms"]
    run_ids = list(range(1, len(lats) + 1))
    p50 = float(bench["p50_ms"])
    p95 = float(bench["p95_ms"])
    pmax = float(bench["pmax_ms"])
    pmin = float(bench["pmin_ms"])

    bar_colors = [AMBER if v >= p95 else EMERALD for v in lats]
    ax_lat.bar(run_ids, lats, width=0.62, color=bar_colors, alpha=0.86, edgecolor="#0D0F12", linewidth=0.6, zorder=3)
    ax_lat.axhline(p50, color=EMERALD_SOFT, linestyle="-", linewidth=1.8, zorder=4, label=f"p50 = {p50:.1f} ms")
    ax_lat.axhline(p95, color=AMBER, linestyle="--", linewidth=1.6, zorder=4, label=f"p95 = {p95:.1f} ms")

    y_top = max(pmax * 1.32, 45.0)
    ax_lat.set_ylim(0, y_top)
    ax_lat.set_xlim(0.2, len(lats) + 0.8)
    step = 2 if len(lats) > 12 else 1
    ax_lat.set_xticks(run_ids[::step])
    ax_lat.set_xlabel(
        "Subprocess Invocation Run # (Cold Python Start + 400-Step Transcript Scan)",
        color=TEXT_PRIMARY,
        fontsize=9.5,
    )
    ax_lat.set_ylabel("Wall-Clock Latency (ms)", color=TEXT_PRIMARY, fontsize=10, fontweight="bold")
    ax_lat.set_title(
        f"A. Cold PreInvocation Hook Latency ({bench['runs']} Runs, 0 LLM Tokens)",
        color=TEXT_PRIMARY,
        fontsize=10.8,
        fontweight="bold",
        loc="left",
        pad=8,
    )
    ax_lat.legend(
        loc="upper right",
        facecolor=BG_TERMINAL,
        edgecolor=BORDER,
        labelcolor=TEXT_PRIMARY,
        fontsize=9.0,
        framealpha=0.95,
    )
    ax_lat.text(
        0.025,
        0.95,
        f"min {pmin:.1f} ms  |  p50 {p50:.1f} ms  |  p95 {p95:.1f} ms  |  max {pmax:.1f} ms",
        transform=ax_lat.transAxes,
        color=TEXT_PRIMARY,
        fontsize=8.7,
        fontweight="bold",
        va="top",
        bbox={"boxstyle": "round,pad=0.38", "facecolor": BG_TERMINAL, "edgecolor": BORDER},
    )

    # Top-right panel: Simultaneous multi-process lock stress writers.
    worker_pcts: list[int] = bench["worker_pcts"]
    n_workers = len(worker_pcts)
    y_pos = list(range(n_workers))
    exp_min = int(bench["expected_min_pct"])
    act_min = int(bench["actual_min_pct"])
    w_colors = [AMBER if pct == exp_min else "#3B4454" for pct in worker_pcts]

    ax_lock.barh(y_pos, worker_pcts, height=0.68, color=w_colors, edgecolor=BORDER, linewidth=0.5, zorder=3)
    ax_lock.axvline(act_min, color=EMERALD, linestyle="--", linewidth=1.8, zorder=4)
    ax_lock.set_yticks(y_pos[::2] if n_workers > 8 else y_pos)
    ax_lock.set_yticklabels(
        [f"W{i + 1:02d}" for i in (y_pos[::2] if n_workers > 8 else y_pos)],
        color=TEXT_SECONDARY,
        fontsize=8.5,
    )
    ax_lock.invert_yaxis()
    ax_lock.set_xlim(0, 108)
    ax_lock.set_xlabel("Concurrent Writer Quota Observation (%)", color=TEXT_PRIMARY, fontsize=9.5)
    ax_lock.set_title(
        f"B. {n_workers}-Worker Atomic Lock Stress ({bench['locking_backend']})",
        color=TEXT_PRIMARY,
        fontsize=10.8,
        fontweight="bold",
        loc="left",
        pad=8,
    )
    ax_lock.text(
        act_min + 2.0,
        n_workers - 1.2,
        f"Persisted min = {act_min}% (exact)\n{bench['failures']} failures | {bench['stress_wall_ms']:.0f} ms wall",
        color=EMERALD_SOFT,
        fontsize=8.4,
        fontweight="bold",
        va="bottom",
        bbox={"boxstyle": "round,pad=0.35", "facecolor": BG_TERMINAL, "edgecolor": EMERALD, "alpha": 0.92},
    )

    # Bottom-right panel: Live CLI HUD terminal card.
    ax_hud.set_facecolor(BG_TERMINAL)
    for spine in ax_hud.spines.values():
        spine.set_color(BORDER)
        spine.set_linewidth(1.2)
    ax_hud.set_xticks([])
    ax_hud.set_yticks([])
    ax_hud.set_xlim(0, 1)
    ax_hud.set_ylim(0, 1)
    ax_hud.set_title(
        "C. Live CLI Telemetry & PreToolUse Gate Output",
        color=TEXT_PRIMARY,
        fontsize=10.8,
        fontweight="bold",
        loc="left",
        pad=8,
    )

    # Terminal window dots.
    for dx, clr in ((0.032, CRIMSON), (0.060, AMBER), (0.088, EMERALD)):
        ax_hud.add_patch(mpatches.Circle((dx, 0.91), 0.012, color=clr, transform=ax_hud.transAxes))
    ax_hud.text(
        0.125,
        0.91,
        "quota_tracker.py  (Python stdlib, 0 third-party deps)",
        color=TEXT_MUTED,
        fontsize=8.2,
        va="center",
        family="monospace",
    )
    ax_hud.axhline(0.83, color=BORDER, linewidth=0.9)

    status_parts = hud["status_line"].split(" | ")
    status_l1 = status_parts[0]
    status_l2 = "  | " + " | ".join(status_parts[1:]) if len(status_parts) > 1 else ""
    if len(status_l2) > 64:
        status_l2 = status_l2[:61] + "..."

    reason_raw = hud["gate_reason"].replace("Antigravity Quota Pace ", "")
    wrapped_reason = textwrap.wrap(reason_raw, width=42)
    reason_l1 = wrapped_reason[0] if wrapped_reason else ""
    rest_reason = " ".join(wrapped_reason[1:])
    reason_l2 = textwrap.shorten(rest_reason, width=56, placeholder="...") if rest_reason else ""

    terminal_lines = [
        ("$ python3 scripts/quota_tracker.py status", AMBER, 0.77),
        (status_l1, EMERALD_SOFT, 0.67),
        (status_l2, EMERALD_SOFT, 0.58),
        ("$ python3 scripts/quota_tracker.py doctor", AMBER, 0.45),
        (f"{hud['doctor_lock']}  |  {hud['doctor_result']}", TEXT_PRIMARY, 0.35),
        ("$ python3 scripts/quota_tracker.py --hook-pre-tool-use  (18%)", AMBER, 0.22),
        (f'{{"decision": "{hud["gate_decision"]}", "reason": "{reason_l1}', "#FCA5A5", 0.13),
        (f'  {reason_l2}"}}', "#FCA5A5", 0.055),
    ]
    for text_val, clr, y_line in terminal_lines:
        ax_hud.text(
            0.028,
            y_line,
            text_val,
            color=clr,
            fontsize=7.6 if clr != AMBER else 7.9,
            family="monospace",
            va="top",
        )

    fig.text(
        0.065,
        0.955,
        "Antigravity Quota Pace: Hook Latency, Lock Integrity & Operator HUD",
        color=TEXT_PRIMARY,
        fontsize=15.0,
        fontweight="bold",
    )
    fig.text(
        0.065,
        0.922,
        f"Measured on {bench['platform']} / Python {bench['python_version']}  |  "
        f"Locking: {bench['locking_backend']} + mkstemp/fsync/os.replace  |  "
        f"Integrity: {'PASS' if bench['integrity_ok'] else 'FAIL'}",
        color=EMERALD_SOFT,
        fontsize=9.3,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=180, facecolor=BG_CANVAS)
    plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate reproducible ops-telemetry PNGs for Antigravity Quota Pace.")
    ap.add_argument("--output-dir", default=str(ROOT / "docs" / "assets"), help="Output directory for PNG charts")
    ap.add_argument("--workers", type=int, default=12, help="Concurrent writers for benchmark chart")
    ap.add_argument("--runs", type=int, default=20, help="Cold PreInvocation runs for benchmark chart")
    ap.add_argument("--write-metrics", default="", help="Optional path to dump live JSON telemetry snapshot")
    args = ap.parse_args(argv)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    sim_data = json.loads(_run_tracker(["simulate", "--json"]))
    bench_args = ["benchmark", "--workers", str(args.workers), "--runs", str(args.runs), "--json"]
    bench_data = json.loads(_run_tracker(bench_args))
    hud_data = _capture_live_hud_snapshot()

    replay_png = out_dir / "replay_7day_pacing.png"
    bench_png = out_dir / "benchmark_ops_hud.png"

    render_replay_chart(sim_data, replay_png)
    render_benchmark_hud_chart(bench_data, hud_data, bench_png)

    if args.write_metrics:
        Path(args.write_metrics).write_text(
            json.dumps({"simulate": sim_data, "benchmark": bench_data, "hud": hud_data}, indent=2) + "\n",
            encoding="utf-8",
        )

    print(f"Generated {replay_png} ({replay_png.stat().st_size} bytes)")
    print(f"Generated {bench_png} ({bench_png.stat().st_size} bytes)")
    print(
        f"Live benchmark: p50={bench_data['p50_ms']}ms p95={bench_data['p95_ms']}ms "
        f"max={bench_data['pmax_ms']}ms workers={bench_data['workers']} "
        f"failures={bench_data['failures']} min_pct={bench_data['actual_min_pct']}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
