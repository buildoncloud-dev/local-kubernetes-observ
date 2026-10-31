#!/usr/bin/env python3
"""Show the multi-window multi-burn-rate SLOs and their alert state.

Reads the windows straight out of slo/slo.yaml, so this script can never drift
from the rules Prometheus is actually evaluating.

  python scripts/burnrate.py                 # one table
  python scripts/burnrate.py --wait 900      # block until the fast burn alert fires
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import yaml

# sys.path[0] is not always the script directory (python -P / safe_path builds).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import k8s

PROM = k8s.HOSTS["prometheus"]
ROOT = Path(__file__).resolve().parents[1]


def prom_query(expr: str) -> list:
    url = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    data = k8s.http_json(url)
    if data.get("status") != "success":
        raise RuntimeError(f"prometheus rejected query: {data}")
    return data["data"]["result"]


def prom_scalar(expr: str) -> float | None:
    result = prom_query(expr)
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def spec() -> tuple[str, list[dict]]:
    doc = yaml.safe_load((ROOT / "slo" / "slo.yaml").read_text(encoding="utf-8"))
    return doc["spec"]["service"], doc["spec"]["slos"]


def burn_rows() -> list[dict]:
    service, slos = spec()
    rows: list[dict] = []
    for slo in slos:
        name = slo["name"]
        selector = '{service="%s",slo="%s"}' % (service, name)
        for window in slo["alerting"]["windows"]:
            long_window = window["longWindow"]
            expr = (f"slo:sli_error:ratio_rate{long_window}{selector}"
                    f" / slo:error_budget:ratio{selector}")
            rows.append({
                "slo": name,
                "long": long_window,
                "short": window["shortWindow"],
                "threshold": float(window["burnRate"]),
                "severity": window.get("severity", "ticket"),
                "burn": prom_scalar(expr),
                "alert": f"{slo['alerting']['name']}BurnRate{long_window}",
            })
    return rows


def alert_states() -> dict[str, str]:
    data = k8s.http_json(PROM + "/api/v1/rules?type=alert")
    states: dict[str, str] = {}
    for group in data.get("data", {}).get("groups", []):
        for rule in group.get("rules", []):
            if rule.get("name"):
                states[rule["name"]] = rule.get("state", "unknown")
    return states


def print_report(rows: list[dict], states: dict[str, str]) -> None:
    if not rows:
        print("no SLO rows (is slo/slo.yaml valid?)")
        return

    print(f"{'SLO':<14}{'window':<10}{'fires at':>9}{'burn rate':>12}  {'state':<9}alert")
    print("-" * 92)
    for row in rows:
        burn = row["burn"]
        burn_text = "n/a" if burn is None else f"{burn:.2f}x"
        state = states.get(row["alert"], "not loaded")
        flag = " <== FIRING" if state == "firing" else ""
        print(f"{row['slo']:<14}{row['long']:<10}{row['threshold']:>8.1f}x{burn_text:>12}  {state:<9}{row['alert']}{flag}")
    print("-" * 92)
    print("burn rate = current error ratio / error budget ratio; an alert fires when the long AND")
    print("the short window both exceed the threshold for 2m. Alerts come from deploy/generated/slo-rules.yaml.")


def watch_for(names: list[str], timeout: float = 900, interval: float = 15) -> dict[str, float]:
    """Poll until every alert in `names` is firing. Returns name -> first-seen ts."""
    fired: dict[str, float] = {}
    started = time.time()
    deadline = started + timeout
    print(f"  waiting for {', '.join(names)} (timeout {int(timeout)}s)", flush=True)

    while time.time() < deadline:
        states = alert_states()
        for name in names:
            if name not in fired and states.get(name) == "firing":
                fired[name] = time.time()

        burn_1h = prom_scalar(
            'slo:sli_error:ratio_rate1h{service="web",slo="availability"}'
            ' / slo:error_budget:ratio{service="web",slo="availability"}')
        slow_ratio = prom_scalar('slo:sli_error:ratio_rate10m{service="web",slo="latency"}')
        burn_text = "n/a" if burn_1h is None else f"{burn_1h:.2f}x"
        slow_text = "n/a" if slow_ratio is None else f"{slow_ratio * 100:.1f}%"
        print(f"  t+{int(time.time() - started):>4}s  burn(1h)={burn_text:<9} slow(10m)={slow_text:<8} "
              f"firing={sorted(fired) or '-'}", flush=True)

        if len(fired) == len(names):
            return fired
        time.sleep(interval)

    return fired


def main() -> int:
    parser = argparse.ArgumentParser(description="SLO burn-rate report")
    parser.add_argument("--wait", type=float, default=0,
                        help="seconds to wait for the fast availability burn-rate alert")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.wait:
        fired = watch_for(["WebAvailabilityBurnRate1h"], timeout=args.wait)

    rows = burn_rows()
    states = alert_states()
    if args.json:
        print(json.dumps({"rows": rows, "states": states}, default=str))
    else:
        print_report(rows, states)

    if args.wait and "WebAvailabilityBurnRate1h" not in fired:
        print("\nRESULT alert did not fire within the timeout", file=sys.stderr)
        return 1
    if args.wait:
        print("\nRESULT alert fired")
    return 0


if __name__ == "__main__":
    sys.exit(main())
