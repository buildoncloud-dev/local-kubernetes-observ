#!/usr/bin/env python3
"""Compile slo/slo.yaml into a PrometheusRule (multi-window, multi-burn-rate).

Input : slo/slo.yaml  (Sloth-compatible PrometheusServiceLevel)
Output: deploy/generated/slo-rules.yaml

Why a generator instead of `sloth generate`: the demo must run with nothing but
python + kubectl, and the generated rule structure is the interesting part, so it
is worth being able to read the compiler. The emitted windows/thresholds follow
the Google SRE workbook: 14.4x/1h+5m (page), 6x/6h+30m (page), 1x/3d+6h (ticket).
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "slo" / "slo.yaml"
OUT = ROOT / "deploy" / "generated" / "slo-rules.yaml"


def num(x: float) -> str:
    """Render 0.995/0.05/0.005 without float noise."""
    s = f"{x:.10f}".rstrip("0").rstrip(".")
    return s or "0"


def window_slug(w: str) -> str:
    return w.replace(" ", "")


def rule_group(service: str, slo: dict) -> str:
    name = slo["name"]
    objective = float(slo["objective"])
    labels = "{service=\"%s\",slo=\"%s\"}" % (service, name)

    error_query = slo["sli"]["events"]["errorQuery"]
    total_query = slo["sli"]["events"]["totalQuery"]
    windows = slo["alerting"]["windows"]

    # Every distinct window that is referenced has to be recorded first.
    used: list[str] = []
    for w in windows:
        for key in ("longWindow", "shortWindow"):
            if w[key] not in used:
                used.append(w[key])

    lines: list[str] = []
    lines.append("apiVersion: monitoring.coreos.com/v1")
    lines.append("kind: PrometheusRule")
    lines.append("metadata:")
    lines.append(f"  name: slo-{service}-{name}")
    lines.append("  namespace: observability")
    lines.append("  labels:")
    lines.append("    app.kubernetes.io/part-of: otel-oac")
    lines.append(f"    slo: {name}")
    lines.append("spec:")
    lines.append("  groups:")
    lines.append(f"    - name: slo:{service}:{name}")
    lines.append("      interval: 30s")
    lines.append("      rules:")

    def add_record(record: str, expr: str, extra: str = "") -> None:
        lines.append(f"        - record: {record}")
        lines.append(f"          expr: {expr}")
        lines.append("          labels:")
        lines.append(f"            service: {service}")
        lines.append(f"            slo: {name}")
        if extra:
            lines.append(f"            {extra}")

    for w in used:
        slug = window_slug(w)
        # {{.window}} is Sloth template syntax: literal replace, never str.format
        # (the PromQL label braces would be parsed as format fields).
        err = " ".join(error_query.replace("{{.window}}", w).split())
        tot = " ".join(total_query.replace("{{.window}}", w).split())
        add_record(f"slo:sli_error:ratio_rate{slug}", f"({err}) / ({tot})")

    add_record("slo:objective:ratio", f"vector({num(objective / 100.0)})")
    add_record("slo:error_budget:ratio", f"vector({num(1.0 - objective / 100.0)})")

    for w in windows:
        burn = float(w["burnRate"])
        long_w = window_slug(w["longWindow"])
        short_w = window_slug(w["shortWindow"])
        severity = w.get("severity", "ticket")
        alert = f"{slo['alerting']['name']}BurnRate{long_w}"

        lines.append(f"        - alert: {alert}")
        lines.append("          expr: |")
        lines.append("            (")
        lines.append(f"              slo:sli_error:ratio_rate{long_w}{labels}")
        lines.append(f"                > ({num(burn)} * slo:error_budget:ratio{labels})")
        lines.append("            )")
        lines.append("            and")
        lines.append("            (")
        lines.append(f"              slo:sli_error:ratio_rate{short_w}{labels}")
        lines.append(f"                > ({num(burn)} * slo:error_budget:ratio{labels})")
        lines.append("            )")
        lines.append("          for: 2m")
        lines.append("          labels:")
        lines.append(f"            severity: {severity}")
        lines.append("            team: platform")
        lines.append(f"            long_window: \"{w['longWindow']}\"")
        lines.append(f"            short_window: \"{w['shortWindow']}\"")
        lines.append(f"            burn_rate: \"{num(burn)}\"")
        lines.append("          annotations:")
        lines.append(
            f"            summary: \"{service}/{name}: burning error budget {num(burn)}x "
            f"over {w['longWindow']} (short window {w['shortWindow']})\""
        )
        lines.append(
            f"            description: \"{slo['description']}. "
            f"Objective {num(objective)}%. Alert fires when the {w['longWindow']} error ratio exceeds "
            f"{num(burn)}x the error budget ({num(((100.0 - objective) / 100.0) * burn * 100.0)}% of requests).\""
        )
        lines.append(
            "            runbook_url: \"https://github.com/example/otel-oac/blob/main/README.md#troubleshooting\""
        )

    return "\n".join(lines)


def main() -> int:
    doc = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    service = doc["spec"]["service"]
    slos = doc["spec"]["slos"]

    groups = "\n---\n".join(rule_group(service, slo) for slo in slos)
    header = (
        "# GENERATED FILE - edit slo/slo.yaml and run `make slo`.\n"
        f"# source: slo/slo.yaml (service {service}, {len(slos)} SLOs)\n"
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(header + groups + "\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(slos)} SLOs, {sum(len(s['alerting']['windows']) for s in slos)} burn-rate alerts)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
