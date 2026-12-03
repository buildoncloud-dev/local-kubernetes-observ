#!/usr/bin/env python3
"""Capture live-cluster evidence for the demo run into results/runs/<date>/.

Reads only from the running cluster (kubectl + the three NodePort URLs) and
writes one file per subject. No number in results/ comes from anywhere else.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import k8s  # noqa: E402

OUT = ROOT / "results" / "runs" / "2026-11-27"
OUT.mkdir(parents=True, exist_ok=True)
NS = "observability"


def sh(cmd, check=False):
    p = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def write(name, text):
    (OUT / name).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    print(f"wrote {name} ({len(text)} bytes)", flush=True)


def prom(path):
    return k8s.http_json(k8s.HOSTS["prometheus"] + path)


def grafana(path):
    return k8s.http_json(k8s.HOSTS["grafana"] + path, auth=k8s.grafana_auth())


def main():
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # 1. tool + workload versions
    parts = [f"captured_at_utc: {stamp}", ""]
    for label, cmd in [
        ("kind", ["kind", "version"]),
        ("kubectl", ["kubectl", "version", "--client=true"]),
        ("helm", ["helm", "version"]),
        ("docker", ["docker", "version", "--format", "{{.Client.Version}} / {{.Server.Version}}"]),
        ("docker_cgroup", ["docker", "info", "--format", "CgroupVersion={{.CgroupVersion}} MemTotal={{.MemTotal}} NCPU={{.NCPU}}"]),
        ("kind_clusters", ["kind", "get", "clusters"]),
        ("nodes_wide", ["kubectl", "get", "nodes", "-o", "wide"]),
        ("helm_list", ["helm", "list", "-n", NS, "-o", "json"]),
        ("collector_images", ["kubectl", "-n", NS, "get", "pods", "-l", "app in (otel-agent,otel-gateway)", "-o", "jsonpath={range .items[*]}{.metadata.name}{\"\\t\"}{.spec.containers[0].image}{\"\\n\"}{end}"]),
        ("pods_wide", ["kubectl", "-n", NS, "get", "pods", "-o", "wide"]),
        ("workloads", ["kubectl", "-n", NS, "get", "deploy,ds,svc", "-o", "wide"]),
    ]:
        rc, out = sh(cmd)
        parts.append(f"$ {' '.join(cmd)}   # exit={rc}")
        parts.append(out.rstrip())
        parts.append("")
    write("evidence-versions.txt", "\n".join(parts))

    # 2. collector config actually mounted in the cluster vs the repo files
    parts = []
    for cm, local in [("otel-agent-config", "collector/agent.yaml"),
                      ("otel-gateway-config", "collector/gateway.yaml")]:
        rc, out = sh(["kubectl", "-n", NS, "get", "cm", cm, "-o", "json"])
        data = json.loads(out)["data"] if rc == 0 and out.strip().startswith("{") else {}
        live = data.get("config.yaml", "")
        (OUT / f"live-{cm}.yaml").write_text(live, encoding="utf-8")
        repo = (ROOT / local).read_text(encoding="utf-8")
        rc2, sums = sh(["sha256sum", f"{OUT}/live-{cm}.yaml", local])
        parts.append(f"== {cm} (live ConfigMap key config.yaml) vs {local}")
        parts.append(sums.rstrip())
        parts.append("identical: " + str(live.strip() == repo.strip()))
        parts.append("")
    rc, out = sh(["kubectl", "-n", NS, "get", "cm", "otel-gateway-config",
                  "-o", "jsonpath={.data.config\\.yaml}"])
    policy = [l for l in out.splitlines() if "tail_sampling" in l or "probability" in l
              or "threshold_ms" in l or "status_codes" in l or "decision_wait" in l
              or "name: keep" in l or "name: baseline" in l]
    parts.append("== tail_sampling block as mounted in the cluster")
    parts.extend(policy)
    write("evidence-collector-config.txt", "\n".join(parts))

    # 3. dashboards + datasources provisioned from Git
    dash = grafana("/api/search?type=dash-db&limit=100")
    ds = grafana("/api/datasources")
    rc, cms = sh(["kubectl", "-n", NS, "get", "cm", "-l", "grafana_dashboard=1",
                  "-o", "custom-columns=NAME:.metadata.name,LABELS:.metadata.labels.grafana_folder"])
    rc2, dscm = sh(["kubectl", "-n", NS, "get", "cm", "-l", "grafana_datasource=1", "-o", "name"])
    lines = ["dashboard UIDs visible in Grafana:"]
    for d in dash:
        lines.append(f"  {d.get('uid'):<16} {d.get('title')}  folder={d.get('folderTitle')}")
    lines.append("")
    lines.append("datasource UIDs:")
    for d in ds:
        lines.append(f"  {d.get('uid'):<16} {d.get('name')}  type={d.get('type')}  url={d.get('url')}")
    lines.append("")
    lines.append("$ kubectl -n observability get cm -l grafana_dashboard=1")
    lines.append(cms.rstrip())
    lines.append("$ kubectl -n observability get cm -l grafana_datasource=1")
    lines.append(dscm.rstrip())
    write("evidence-grafana.txt", "\n".join(lines))

    # 4. Prometheus: loaded SLO alert rules + tail-sampling counters
    rules = prom("/api/v1/rules?type=alert")
    names = []
    for g in rules["data"]["groups"]:
        for r in g["rules"]:
            if r["name"].startswith(("WebAvailabilityBurnRate", "WebLatencyBurnRate")):
                names.append((r["name"], r.get("state"), r.get("health"), g["name"]))
    lines = [f"SLO burn-rate alert rules loaded: {len(names)}"]
    for n, st, h, g in sorted(names):
        lines.append(f"  {n:<32} state={st:<9} health={h:<9} group={g}")
    q = {
        "spans in (receiver accepted, rate 2m)": 'sum(rate(otelcol_receiver_accepted_spans[2m]))',
        "spans out to Tempo (exporter sent, rate 2m)": 'sum(rate(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[2m]))',
        "tail_sampling decisions: sampled": 'sum(otelcol_processor_tail_sampling_count_traces_sampled{policy="keep-errors",sampled="true"})',
        "tail_sampling decisions: not sampled (baseline-10pct)": 'sum(otelcol_processor_tail_sampling_count_traces_sampled{policy="baseline-10pct",sampled="false"})',
        "spans in, whole campaign (increase 40m)": 'sum(increase(otelcol_receiver_accepted_spans[40m]))',
        "spans out to Tempo, whole campaign (increase 40m)": 'sum(increase(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[40m]))',
        "SLI error ratio 1h": 'slo:sli_error:ratio_rate1h{service="web",slo="availability"}',
        "error budget": 'slo:error_budget:ratio{service="web",slo="availability"}',
    }
    lines.append("")
    for label, expr in q.items():
        try:
            r = prom("/api/v1/query?" + k8s.urllib.parse.urlencode({"query": expr}))
            val = r["data"]["result"][0]["value"][1] if r["data"]["result"] else "no data"
        except Exception as exc:
            val = f"error {exc}"
        lines.append(f"  {label:<58} = {val}")
    write("evidence-prometheus.txt", "\n".join(lines))

    # 5. Loki: redaction + trace_id present on log lines
    now = time.time()
    def loki_query(needle, limit=5):
        params = {
            "query": '{job=~".+"} |= `%s`' % needle,
            "start": str(int((now - 3600) * 1e9)),
            "end": str(int(now * 1e9)),
            "limit": str(limit),
            "direction": "backward",
        }
        return k8s.grafana_proxy("oac-loki", "/loki/api/v1/query_range", params)

    raw = loki_query("@example.com", 20)
    red = loki_query("***@***", 5)
    tr = loki_query("trace_id=", 3)
    raw_lines = sum(len(s.get("values", [])) for s in raw.get("data", {}).get("result", []))
    red_lines = sum(len(s.get("values", [])) for s in red.get("data", {}).get("result", []))
    lines = [f"loki query window: last 60 min, captured {stamp}",
             f"lines matching '@example.com' (raw PII)      : {raw_lines}",
             f"lines matching '***@***'  (redacted)         : {red_lines}",
             "", "sample redacted lines:"]
    for s in red.get("data", {}).get("result", [])[:2]:
        for _, line in s.get("values", [])[:2]:
            lines.append("  " + line[:300])
    lines.append("")
    lines.append("sample lines carrying trace_id:")
    for s in tr.get("data", {}).get("result", [])[:1]:
        for _, line in s.get("values", [])[:2]:
            lines.append("  " + line[:300])
    write("evidence-loki.txt", "\n".join(lines))

    # 6. Tempo: one complete trace, its spans and services
    data = k8s.grafana_proxy("oac-tempo", "/api/search", {"limit": "5",
                                                         "start": str(int(now - 600)),
                                                         "end": str(int(now)), "q": "{}"})
    traces = data.get("traces") or []
    lines = [f"tempo search (last 10 min): {len(traces)} traces"]
    for t in traces[:5]:
        lines.append(f"  {t.get('traceID')}  root={t.get('rootServiceName')}  spans={t.get('spanSet', {}).get('spans')}")
    if traces:
        tid = traces[0]["traceID"]
        tr_data = k8s.grafana_proxy("oac-tempo", f"/api/traces/{tid}")
        batches = tr_data.get("batches", [])
        svc = {}
        spans = 0
        for b in batches:
            name = ""
            for a in b.get("resource", {}).get("attributes", []):
                if a.get("key") == "service.name":
                    name = a["value"].get("stringValue", "")
            for ss in b.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    spans += 1
                    svc[name] = svc.get(name, 0) + 1
        lines.append("")
        lines.append(f"trace {tid}: {spans} spans across {len(svc)} services")
        for k, v in sorted(svc.items()):
            lines.append(f"  {k:<14} {v} span(s)")
    write("evidence-tempo.txt", "\n".join(lines))

    # 7. resource footprint of the single-node cluster
    rc, stats = sh(["docker", "stats", "--no-stream", "--format",
                    "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}", "otel-oac-control-plane"])
    rc2, free = sh(["free", "-m"])
    write("evidence-resources.txt", "docker stats (cluster node container):\n" + stats +
          "\nfree -m (WSL2 VM):\n" + free)


if __name__ == "__main__":
    main()
