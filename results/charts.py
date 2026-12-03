#!/usr/bin/env python3
"""Render the two evidence charts for results/ from measured values only.

Every number is taken from results/runs/2026-11-27/demo-run.log (the run's own
stdout) and results/summary.json. Nothing is estimated.
"""
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
DATA = json.loads((RESULTS / "summary.json").read_text(encoding="utf-8"))
RUN = DATA["runs"][0]

FOOT = ("source: results/runs/2026-11-27/demo-run-3.log (make demo stdout) and results/summary.json | "
        "local kind cluster (kindest/node:v1.34.0, kind v0.33.0) on WSL2 Ubuntu 22.04, 20 vCPU")

# ---------------------------------------------------------------- chart 1
sampling = RUN["measurements"]["tail_sampling"]
fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.6))

labels = ["spans/s into\notel-gateway", "spans/s written\nto Tempo"]
values = [sampling["healthy_before_spans_per_s"], sampling["healthy_after_spans_per_s"]]
bars = ax1.bar(labels, values, color=["#4c72b0", "#55a868"], width=0.55)
for b, v in zip(bars, values):
    ax1.text(b.get_x() + b.get_width() / 2, v + 1.5, f"{v:.3f}", ha="center", fontsize=10)
ax1.set_ylabel("spans / s (2-minute window)")
ax1.set_title(f"Healthy traffic, 2m window: {sampling['healthy_reduction_pct']:.2f}% fewer spans stored",
              fontsize=11)
ax1.set_ylim(0, max(values) * 1.18)
ax1.grid(axis="y", alpha=0.3)

labels2 = ["spans reaching\nthe gateway", "spans written\nto Tempo"]
values2 = [sampling["campaign_before_spans"], sampling["campaign_after_spans"]]
bars2 = ax2.bar(labels2, values2, color=["#4c72b0", "#55a868"], width=0.55)
for b, v in zip(bars2, values2):
    ax2.text(b.get_x() + b.get_width() / 2, v + 600, f"{v:,}", ha="center", fontsize=10)
ax2.set_ylabel("spans (whole fault campaign)")
ax2.set_title(f"Whole campaign: {sampling['campaign_reduction_pct']:.2f}% fewer spans\n"
              "(errors and >500 ms traces kept 100%, so the saving is smaller)",
              fontsize=11)
ax2.set_ylim(0, max(values2) * 1.18)
ax2.grid(axis="y", alpha=0.3)

fig.suptitle("Tail sampling at otel-gateway — measured by the collector's own metrics", fontsize=13)
fig.text(0.01, 0.01, FOOT, fontsize=7, color="#444")
fig.tight_layout(rect=(0, 0.04, 1, 0.94))
fig.savefig(RESULTS / "chart-tail-sampling.png", dpi=160)
plt.close(fig)

# ---------------------------------------------------------------- chart 2
burn = RUN["measurements"]["burn_rate_series"]
threshold = RUN["measurements"]["alert_threshold_burn"]
xs = [p["seconds_after_fault"] for p in burn]
ys = [p["burn_rate_1h"] for p in burn]

fig, ax = plt.subplots(figsize=(9, 4.8))
ax.plot(xs, ys, marker="o", color="#c44e52", linewidth=2, label="availability burn rate (1h window)")
ax.axhline(threshold, color="#555", linestyle="--", linewidth=1.4,
           label=f"page threshold {threshold}x (14.4 x 0.5% budget)")
ax.fill_between(xs, 0, ys, color="#c44e52", alpha=0.12)
fired_at = RUN["measurements"]["time_to_detect_s"]
if isinstance(fired_at, dict):
    fired_at = fired_at["value"]
ax.axvline(fired_at, color="#4c72b0", linestyle=":", linewidth=1.6)
ax.annotate(f"WebAvailabilityBurnRate1h\nfiring at t+{fired_at}s ({ys[-1]:.2f}x)",
            xy=(fired_at, ys[-1]), xytext=(fired_at - 6, ys[-1] - 14),
            fontsize=9, color="#4c72b0", ha="right", va="top")
ax.set_xlabel("seconds after fault injection (UTC-timed load phase)")
ax.set_ylabel("burn rate (x error budget)")
ax.set_title("Availability burn rate (1h window) against the 14.4x page threshold — page fired at t+165s\n"
             "(this 1h window already carried earlier incidents in the same session, so it starts at 74x)",
             fontsize=10.5)
ax.set_xlim(0, max(xs) + 10)
ax.set_ylim(0, max(ys) * 1.15)
ax.grid(alpha=0.3)
ax.legend(loc="upper left", fontsize=9)
fig.text(0.01, 0.01, FOOT + " | burn rate polled every 15s by scripts/burnrate.py",
         fontsize=7, color="#444")
fig.tight_layout(rect=(0, 0.05, 1, 1))
fig.savefig(RESULTS / "chart-burn-rate.png", dpi=160)
plt.close(fig)

print("wrote chart-tail-sampling.png and chart-burn-rate.png")
