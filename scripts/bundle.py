#!/usr/bin/env python3
"""Bundle the code artefacts into Kubernetes manifests.

  collector/*.yaml              -> ConfigMaps otel-agent-config / otel-gateway-config
  grafana/dashboards/*.json      -> ConfigMap oac-dashboards (sidecar label)

Everything is validated on the way through (YAML parses, JSON parses) so a typo
fails here instead of inside a collector pod at 2am.

Output: deploy/generated/collector-configs.yaml, deploy/generated/dashboards.yaml
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "deploy" / "generated"
NS = "observability"


def block(text: str, indent: int = 4) -> str:
    pad = " " * indent
    return "\n".join(pad + line if line else "" for line in text.splitlines())


def configmap(name: str, key: str, payload: str, extra_labels: dict[str, str] | None = None) -> str:
    labels = {"app.kubernetes.io/part-of": "otel-oac"}
    if extra_labels:
        labels.update(extra_labels)
    label_block = "\n".join(f'    {k}: "{v}"' for k, v in labels.items())
    return (
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        f"  name: {name}\n"
        f"  namespace: {NS}\n"
        "  labels:\n"
        f"{label_block}\n"
        "data:\n"
        f"  {key}: |\n"
        f"{block(payload)}\n"
    )


def collector_configmaps() -> str:
    docs = []
    for source, name in (("agent", "otel-agent-config"), ("gateway", "otel-gateway-config")):
        path = ROOT / "collector" / f"{source}.yaml"
        raw = path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        if not isinstance(parsed, dict) or "receivers" not in parsed:
            raise SystemExit(f"{path} does not look like a collector config")
        docs.append(f"# from collector/{source}.yaml\n" + configmap(name, "config.yaml", raw.rstrip()))

    out = OUT_DIR / "collector-configs.yaml"
    out.write_text("---\n".join(docs), encoding="utf-8")
    return str(out.relative_to(ROOT))


def dashboard_configmap() -> str:
    data: dict[str, str] = {}
    for path in sorted((ROOT / "grafana" / "dashboards").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if "uid" not in doc or "panels" not in doc:
            raise SystemExit(f"{path.name}: not a provisionable dashboard (uid/panels missing)")
        data[path.stem + ".json"] = json.dumps(doc, indent=2)

    body = ["apiVersion: v1", "kind: ConfigMap", "metadata:", "  name: oac-dashboards",
            f"  namespace: {NS}", "  labels:",
            '    grafana_dashboard: "1"',
            '    app.kubernetes.io/part-of: otel-oac',
            "  annotations:",
            '    grafana_folder: "otel-oac"',
            "data:"]
    for key, payload in data.items():
        body.append(f"  {key}: |")
        body.append(block(payload))

    out = OUT_DIR / "dashboards.yaml"
    out.write_text("\n".join(body) + "\n", encoding="utf-8")
    return str(out.relative_to(ROOT)) + f" ({len(data)} dashboards)"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("wrote " + collector_configmaps())
    print("wrote " + dashboard_configmap())
    return 0


if __name__ == "__main__":
    sys.exit(main())
