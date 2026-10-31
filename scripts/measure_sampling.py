#!/usr/bin/env python3
"""Measure telemetry volume before vs after tail sampling.

The gateway's own metrics tell the whole story:
  in  = otelcol_receiver_accepted_spans   (everything the agent forwarded)
  out = otelcol_exporter_sent_spans{exporter="otlp/tempo"}  (post-sampling)

  python scripts/measure_sampling.py --window 2m
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse

# sys.path[0] is not always the script directory (python -P / safe_path builds).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import k8s

IN_RATE = 'sum(rate(otelcol_receiver_accepted_spans{job="otel-collector-internal"}[%s]))'
OUT_RATE = 'sum(rate(otelcol_exporter_sent_spans{job="otel-collector-internal",exporter="otlp/tempo"}[%s]))'
IN_TOTAL = 'sum(increase(otelcol_receiver_accepted_spans{job="otel-collector-internal"}[%s]))'
OUT_TOTAL = 'sum(increase(otelcol_exporter_sent_spans{job="otel-collector-internal",exporter="otlp/tempo"}[%s]))'
TRACES_KEPT = 'sum(rate(otelcol_exporter_sent_spans{job="otel-collector-internal",exporter="otlp/tempo"}[%s]))'


def scalar(expr: str) -> float | None:
    url = k8s.HOSTS["prometheus"] + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    data = k8s.http_json(url)
    if data.get("status") != "success":
        raise RuntimeError(data)
    result = data["data"]["result"]
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def measure(window: str = "5m") -> dict:
    before = scalar(IN_RATE % window)
    after = scalar(OUT_RATE % window)
    if before is None or after is None:
        _explain_missing()
        raise SystemExit(2)

    reduction = 0.0 if before <= 0 else (1.0 - after / before) * 100.0
    return {
        "window": window,
        "before_rps": round(before, 3),
        "after_rps": round(after, 3),
        "reduction_pct": round(reduction, 2),
        "before_total": scalar(IN_TOTAL % window),
        "after_total": scalar(OUT_TOTAL % window),
    }


def measure_total(window: str = "30m") -> dict:
    """Spans over a whole campaign (mixed healthy/faulty traffic)."""
    before = scalar(IN_TOTAL % window)
    after = scalar(OUT_TOTAL % window)
    if before is None or after is None:
        return {"window": window, "before_total": None, "after_total": None, "reduction_pct": None}
    reduction = 0.0 if before <= 0 else (1.0 - after / before) * 100.0
    return {
        "window": window,
        "before_total": round(before),
        "after_total": round(after),
        "reduction_pct": round(reduction, 2),
    }


def _explain_missing() -> None:
    print("No data for the collector volume metrics. Things to check:", file=sys.stderr)
    print("  1. is the scrape job up?  Prometheus UI -> Status -> Targets -> otel-collector-internal", file=sys.stderr)
    print("  2. has the gateway seen traffic?  curl http://localhost:8000/checkout", file=sys.stderr)
    try:
        names = scalar('count(count by (__name__) ({__name__=~"otelcol_receiver_accepted_.*"}))')
        print(f"  3. otelcol_receiver_accepted_* metric families present: {names}", file=sys.stderr)
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="tail sampling volume reduction")
    parser.add_argument("--window", default="5m")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    result = measure(args.window)
    if args.json:
        print(json.dumps(result))
        return 0

    print(f"window                     {result['window']}")
    print(f"spans in  (before sampling) {result['before_rps']:>10.2f} /s")
    print(f"spans out (written to Tempo) {result['after_rps']:>9.2f} /s")
    print(f"reduction                  {result['reduction_pct']:>10.2f} %")
    print()
    print("policy: keep 100% of error traces, 100% of traces > 500ms, 10% of the rest")
    print("(collector/gateway.yaml -> processors.tail_sampling)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
