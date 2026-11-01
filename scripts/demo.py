#!/usr/bin/env python3
"""`make demo` -- prove the platform end to end, and print the numbers.

  0. bring up kind + charts + workloads (idempotent)
  1. 2 min of healthy traffic          -> measure tail-sampling reduction
  2. ~9 min of injected failure        -> wait for the SLO burn-rate alert to fire
  3. 90 s recovery
  4. assert: sampling, alert, trace<->log correlation, redaction, dashboards, rules

Exit code 0 only if every assertion passes.
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time

# sys.path[0] is not always the script directory (python -P / safe_path builds),
# so make the sibling helper modules importable explicitly.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import burnrate
import k8s
import load
import measure_sampling

LOKI_UID = "oac-loki"
TEMPO_UID = "oac-tempo"
WANTED_DASHBOARDS = {"oac-red", "oac-traces"}
# The loki exporter names its stream label service_name from the resource
# attribute; fall back to job so the assertions do not depend on one label name.
LOKI_SELECTORS = ['{service_name=~".+"}', '{job=~".+"}']


def banner(title: str) -> None:
    print(f"\n== {title} ".ljust(78, "="), flush=True)


def _loki_query(selector: str, needle: str, minutes: int, limit: int) -> list[str]:
    now = time.time()
    data = k8s.grafana_proxy(LOKI_UID, "/loki/api/v1/query_range", {
        "query": selector + " |= `%s`" % needle,
        "start": str(int((now - minutes * 60) * 1_000_000_000)),
        "end": str(int(now * 1_000_000_000)),
        "limit": str(limit),
        "direction": "backward",
    })
    lines: list[str] = []
    for stream in data.get("data", {}).get("result", []):
        for _, line in stream.get("values", []):
            lines.append(line)
    return lines


def loki_lines(needle: str, minutes: int = 60, limit: int = 200) -> list[str]:
    for selector in LOKI_SELECTORS:
        lines = _loki_query(selector, needle, minutes, limit)
        if lines:
            return lines
    return []


def tempo_trace_ids(minutes: int = 60, limit: int = 15) -> list[str]:
    now = time.time()
    base = {"limit": str(limit), "start": str(int(now - minutes * 60)), "end": str(int(now))}
    for extra in ({"q": "{}"}, {"tags": ""}):
        params = dict(base)
        params.update(extra)
        try:
            data = k8s.grafana_proxy(TEMPO_UID, "/api/search", params)
        except Exception:
            continue
        ids = [t.get("traceID") for t in (data.get("traces") or []) if t.get("traceID")]
        if ids:
            return ids
    return []


def grafana_dashboards() -> set[str]:
    data = k8s.http_json(k8s.HOSTS["grafana"] + "/api/search?type=dash-db&limit=100", auth=k8s.grafana_auth())
    return {d.get("uid") for d in data if d.get("uid")}


def slo_alert_names() -> set[str]:
    data = k8s.http_json(k8s.HOSTS["prometheus"] + "/api/v1/rules?type=alert")
    names: set[str] = set()
    for group in data.get("data", {}).get("groups", []):
        for rule in group.get("rules", []):
            name = rule.get("name") or ""
            if name.startswith("WebAvailabilityBurnRate") or name.startswith("WebLatencyBurnRate"):
                names.add(name)
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-up", action="store_true", help="assume the cluster is already up")
    parser.add_argument("--baseline-seconds", type=float, default=120)
    parser.add_argument("--incident-seconds", type=float, default=540)
    parser.add_argument("--recovery-seconds", type=float, default=90)
    args = parser.parse_args()

    print("\n=============== otel-observability-as-code :: demo ===============")

    banner("0/5 bring-up: kind, helm charts, workloads")
    if args.skip_up:
        k8s.wait_http(k8s.HOSTS["prometheus"] + "/-/ready", 90, "prometheus")
        k8s.wait_http(k8s.HOSTS["grafana"] + "/api/health", 90, "grafana")
    else:
        k8s.up()

    checks: list[tuple[str, bool, str]] = []
    phases: list[dict] = []
    healthy: dict = {}
    campaign: dict = {}
    fired: dict[str, float] = {}
    incident_started = 0.0
    incident_elapsed = 0.0

    try:
        # Tempo and Loki are queried through Grafana's datasource proxy, so the
        # only host ports the demo needs are the three kind-published ones.
        k8s.wait_http(k8s.HOSTS["grafana"] + "/api/health", 120, "grafana")

        banner("1/5 baseline: healthy traffic")
        phases.append(load.run_phase(k8s.HOSTS["web"], duration=args.baseline_seconds, rps=20,
                                     errors=False, latency_ms=0, label="baseline"))
        healthy = measure_sampling.measure(window="2m")
        print(f"  tail sampling: {healthy['before_rps']} spans/s in -> "
              f"{healthy['after_rps']} spans/s out = {healthy['reduction_pct']}% reduction", flush=True)

        banner("2/5 incident: 100% 5xx + 1.2s DB latency (error budget burn)")
        incident_started = time.time()
        fault_result: dict = {}

        def drive_incident() -> None:
            fault_result.update(load.run_phase(k8s.HOSTS["web"], duration=args.incident_seconds, rps=25,
                                               errors=True, latency_ms=1200, label="incident",
                                               progress=False))

        thread = threading.Thread(target=drive_incident, daemon=True)
        thread.start()
        fired = burnrate.watch_for(["WebAvailabilityBurnRate1h"],
                                   timeout=args.incident_seconds + 180)
        thread.join()
        incident_elapsed = time.time() - incident_started
        phases.append(fault_result)
        print(f"  incident result: {fault_result.get('requests')} req, "
              f"{fault_result.get('error_rate_pct')}% 5xx, p95 {fault_result.get('p95_ms')}ms", flush=True)

        banner("3/5 recovery: faults off")
        phases.append(load.run_phase(k8s.HOSTS["web"], duration=args.recovery_seconds, rps=20,
                                     errors=False, latency_ms=0, label="recovery"))
        campaign = measure_sampling.measure_total(window=f"{int((time.time() - incident_started) / 60) + 5}m")

        banner("4/5 SLO state")
        burnrate.print_report(burnrate.burn_rows(), burnrate.alert_states())

        banner("5/5 assertions")

        checks.append((
            "tail-sampling reduction (healthy traffic) >= 60%",
            healthy.get("reduction_pct", 0) >= 60.0,
            f"{healthy.get('reduction_pct')}%  ({healthy.get('before_rps')} -> {healthy.get('after_rps')} spans/s)",
        ))

        fired_ok = "WebAvailabilityBurnRate1h" in fired
        took = round(fired["WebAvailabilityBurnRate1h"] - incident_started) if fired_ok else None
        checks.append((
            "availability burn-rate alert fired during the incident",
            fired_ok,
            f"WebAvailabilityBurnRate1h after {took}s" if fired_ok else "never fired",
        ))

        trace_id, log_lines = None, 0
        for attempt in range(3):
            for candidate in tempo_trace_ids():
                # Tempo's JSON drops a leading zero nibble (31 chars instead of 32),
                # so pad back to the canonical trace-id width before matching.
                lines = loki_lines("trace_id=" + candidate.zfill(32))
                if lines:
                    trace_id, log_lines = candidate, len(lines)
                    break
            if trace_id:
                break
            time.sleep(10)  # tail_sampling decision_wait + ingest lag
        checks.append((
            "trace -> logs correlation (trace id present in both Tempo and Loki)",
            trace_id is not None,
            f"{trace_id} found in {log_lines} log line(s)" if trace_id else "no overlapping trace id",
        ))

        raw_emails = loki_lines("@example.com")
        redacted = loki_lines("***@***")
        checks.append((
            "PII redacted before Loki (raw emails = 0, redacted lines > 0)",
            len(raw_emails) == 0 and len(redacted) > 0,
            f"{len(raw_emails)} raw / {len(redacted)} redacted",
        ))

        dashboards = grafana_dashboards()
        checks.append((
            "dashboards provisioned from Git (ConfigMaps)",
            WANTED_DASHBOARDS <= dashboards,
            f"found {sorted(WANTED_DASHBOARDS & dashboards)}",
        ))

        rules = slo_alert_names()
        checks.append((
            "SLO burn-rate rules generated and loaded by Prometheus",
            len(rules) >= 5,
            f"{len(rules)} rules: {', '.join(sorted(rules))}",
        ))
    finally:
        # Nothing to tear down: no port-forwards, no background processes.
        pass

    banner("results")
    for phase in phases:
        if not phase:
            continue
        print(f"  {phase.get('label', '?'):<10} {phase.get('requests', 0):>6} req  "
              f"{phase.get('rps', 0):>5} rps  err {phase.get('error_rate_pct', 0):>6.2f}%  "
              f"p95 {phase.get('p95_ms', 0):>7.1f}ms")

    print()
    print(f"  telemetry volume, healthy 2m window : {healthy.get('before_rps')} -> "
          f"{healthy.get('after_rps')} spans/s  ({healthy.get('reduction_pct')}% reduction)")
    if campaign:
        print(f"  telemetry volume, whole campaign   : {campaign.get('before_total')} -> "
              f"{campaign.get('after_total')} spans  ({campaign.get('reduction_pct')}% reduction)")
        print("    (lower than the healthy number on purpose: every error and every slow trace is kept 100%)")
    print(f"  time to detect (fault -> alert)     : {round(incident_elapsed)}s of faulting traffic")

    print()
    passed = 0
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        print(f"         {detail}")
        passed += 1 if ok else 0

    total = len(checks)
    ok = passed == total
    print(f"\n  {passed}/{total} assertions passed")
    print("\n  Grafana  : " + k8s.HOSTS["grafana"] + "  (user admin; `make status` prints the generated login)  -> folder 'otel-oac'")
    print("  Prometheus: " + k8s.HOSTS["prometheus"] + "/alerts")
    print("\n" + ("DEMO PASSED" if ok else "DEMO FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
