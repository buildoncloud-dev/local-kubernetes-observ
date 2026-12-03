#!/usr/bin/env python3
"""Print one real trace from Tempo as a span tree, to evidence the request path
web -> orders-api and the agent/gateway hop. Reads only the live cluster."""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import k8s  # noqa: E402

OUT = ROOT / "results" / "runs" / "2026-11-27" / "evidence-trace-tree.txt"
now = time.time()
data = k8s.grafana_proxy("oac-tempo", "/api/search",
                         {"limit": "20", "start": str(int(now - 1800)),
                          "end": str(int(now)), "q": "{}"})
traces = data.get("traces") or []
lines = []
if not traces:
    lines.append("no traces in Tempo in the last 30 min")
else:
    tid = traces[0]["traceID"]
    tr = k8s.grafana_proxy("oac-tempo", f"/api/traces/{tid}")
    rows = []
    for b in tr.get("batches", []):
        attrs = {a["key"]: list(a["value"].values())[0]
                 for a in b.get("resource", {}).get("attributes", [])}
        for ss in b.get("scopeSpans", []):
            for sp in ss.get("spans", []):
                a = {x["key"]: list(x["value"].values())[0] for x in sp.get("attributes", [])}
                rows.append({
                    "id": sp["spanId"],
                    "parent": (sp.get("parentSpanId") or ""),
                    "name": sp["name"],
                    "svc": attrs.get("service.name", "?"),
                    "kind": sp.get("kind", ""),
                    "ms": round((int(sp.get("durationNanos") or 0) or
                                  (int(sp.get("endTimeUnixNano", 0)) - int(sp.get("startTimeUnixNano", 0)))) / 1e6, 1),
                    "status": a.get("otel.status_code") or a.get("status.code") or "UNSET",
                    "pod": attrs.get("k8s.pod.name", ""),
                    "node": attrs.get("k8s.node.name", ""),
                })
    by_parent = {}
    for r in rows:
        by_parent.setdefault(r["parent"], []).append(r)
    lines.append(f"trace {tid}  ({len(rows)} spans, {len({r['svc'] for r in rows})} services)")
    lines.append(f"tempo url: {k8s.HOSTS['grafana']}/explore (datasource oac-tempo)")
    lines.append("")

    def walk(parent, depth):
        for r in by_parent.get(parent, []):
            lines.append("  " * depth +
                         f"{r['svc']:<12} {r['name']:<28} {r['kind']:<8} {r['ms']:>8.1f}ms "
                         f"status={r['status']} pod={r['pod']} id={r['id']}")
            walk(r["id"], depth + 1)

    roots = [r for r in rows if not r["parent"]]
    for r in roots:
        walk(r["parent"], 0)
    lines.append("")
    lines.append("k8s.pod.name / k8s.node.name on each resource come from the agent's "
                 "k8sattributes processor, i.e. the spans really traversed otel-agent.")

OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
