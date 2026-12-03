#!/usr/bin/env python3
"""Load generator for the demo: drives /checkout and flips the fault switch.

Stdlib only -- no k6, no locust, no dependency the reviewer has to install.

  python scripts/load.py --rps 25 --duration 120 --errors on --latency-ms 1200
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def request_once(url: str, timeout: float = 5.0) -> tuple[int, float]:
    started = time.perf_counter()
    status = 0
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = resp.status
            resp.read(4096)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            exc.read(4096)
        except Exception:
            pass
    except Exception:
        status = 0
    return status, (time.perf_counter() - started) * 1000.0


def set_fault(base: str, errors: bool | None = None, latency_ms: int | None = None) -> dict:
    params: dict[str, str] = {}
    if errors is not None:
        params["errors"] = "true" if errors else "false"
    if latency_ms is not None:
        params["latency_ms"] = str(latency_ms)

    url = base.rstrip("/") + "/fault?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            state = json.loads(resp.read().decode())
            print(f"  fault switch -> {state}", flush=True)
            return state
    except Exception as exc:  # pragma: no cover - demo convenience
        print(f"  ! fault switch failed: {exc}", flush=True)
        return {}


def summarize(rows: list[tuple[int, float]], duration: float) -> dict:
    total = len(rows)
    if total == 0:
        return {"requests": 0, "errors": 0, "error_rate_pct": 0.0,
                "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "rps": 0.0}

    latencies = sorted(ms for _, ms in rows)

    def pct(q: float) -> float:
        idx = min(len(latencies) - 1, max(0, int(round(q * (len(latencies) - 1)))))
        return round(latencies[idx], 1)

    errors = sum(1 for status, _ in rows if status == 0 or status >= 500)
    return {
        "requests": total,
        "errors": errors,
        "error_rate_pct": round(100.0 * errors / total, 2),
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "p99_ms": pct(0.99),
        "rps": round(total / max(duration, 1.0), 1),
    }


def _worker(url: str, stop_at: float, interval: float,
            rows: list[tuple[int, float]], lock: threading.Lock) -> None:
    while time.time() < stop_at:
        started = time.perf_counter()
        status, ms = request_once(url)
        with lock:
            rows.append((status, ms))
        sleep_for = interval - (time.perf_counter() - started)
        if sleep_for > 0:
            time.sleep(sleep_for)


def run_phase(base: str, path: str = "/checkout", rps: int = 20, duration: float = 60,
              threads: int = 16, errors: bool | None = None, latency_ms: int | None = None,
              label: str = "phase", progress: bool = True) -> dict:
    if errors is not None or latency_ms is not None:
        set_fault(base, errors, latency_ms)

    url = base.rstrip("/") + path
    rows: list[tuple[int, float]] = []
    lock = threading.Lock()
    stop_at = time.time() + duration
    interval = threads / float(rps) if rps > 0 else 0.05

    workers = [threading.Thread(target=_worker, args=(url, stop_at, interval, rows, lock), daemon=True)
               for _ in range(threads)]
    for w in workers:
        w.start()

    if progress:
        while time.time() < stop_at:
            time.sleep(min(30.0, max(0.5, stop_at - time.time())))
            with lock:
                snap = list(rows)
            stats = summarize(snap, max(1.0, duration - (stop_at - time.time())))
            print(f"  [{label}] {stats['requests']:>6} req  err {stats['error_rate_pct']:>6.2f}%  "
                  f"p95 {stats['p95_ms']:>7.1f}ms", flush=True)
    else:
        # quiet mode still has to wait for the phase. Without this the only wait
        # is `join(timeout=10)` per worker below, so a quiet phase returns after
        # threads x 10s (160s with 16 threads) with a partial row count, while
        # the workers keep hammering the target in the background until stop_at.
        while time.time() < stop_at:
            time.sleep(min(5.0, max(0.1, stop_at - time.time())))

    for w in workers:
        w.join(timeout=10)

    result = summarize(rows, duration)
    result["label"] = label
    if progress:
        print(f"  [{label}] done: {result['requests']} req, {result['rps']} rps, "
              f"err {result['error_rate_pct']}%, p95 {result['p95_ms']}ms", flush=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="HTTP load generator with fault injection")
    parser.add_argument("--base", default=os.environ.get("WEB_URL", "http://127.0.0.1:30080"),
                        help="frontend base URL (default: WEB_URL or http://127.0.0.1:30080)")
    parser.add_argument("--path", default="/checkout")
    parser.add_argument("--rps", type=int, default=20)
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--threads", type=int, default=16)
    parser.add_argument("--errors", choices=["on", "off"], default=None)
    parser.add_argument("--latency-ms", type=int, default=None)
    parser.add_argument("--label", default="load")
    args = parser.parse_args()

    errors = None if args.errors is None else args.errors == "on"
    result = run_phase(args.base, path=args.path, rps=args.rps, duration=args.duration,
                       threads=args.threads, errors=errors, latency_ms=args.latency_ms,
                       label=args.label)
    print("RESULT " + json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
