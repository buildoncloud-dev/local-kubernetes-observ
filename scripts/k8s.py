#!/usr/bin/env python3
"""kind + helm + kubectl plumbing for the otel-observability-as-code POC.

`python scripts/k8s.py up` is idempotent: it downloads kind if it is missing,
creates the cluster only when needed, rebuilds and loads the two images, upgrades
the three charts, regenerates manifests from source, and waits for rollouts.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLUSTER = "otel-oac"
NS = "observability"
KIND_VERSION = "v0.24.0"

REPOS = {
    "prometheus-community": "https://prometheus-community.github.io/helm-charts",
    "grafana": "https://grafana.github.io/helm-charts",
}

# release, chart, values file, helm timeout
CHARTS = [
    ("kube-prometheus-stack", "prometheus-community/kube-prometheus-stack",
     "charts/kube-prometheus-stack.values.yaml", "12m"),
    ("tempo", "grafana/tempo", "charts/tempo.values.yaml", "8m"),
    ("loki", "grafana/loki", "charts/loki.values.yaml", "8m"),
]

IMAGES = [
    ("otel-oac/backend:dev", "services/backend"),
    ("otel-oac/frontend:dev", "services/frontend"),
]

# Kind maps these host ports in kind/cluster.yaml, so nothing needs port-forward
# for the demo itself. They mirror the NodePorts exactly: one rule to remember.
# 127.0.0.1, not localhost: `localhost` prefers ::1 on Windows and the kind port
# publish is IPv4-only, which adds ~2s to every request before it falls back.
HOSTS = {
    "web": os.environ.get("WEB_URL", "http://127.0.0.1:30080"),
    "prometheus": os.environ.get("PROM_URL", "http://127.0.0.1:30090"),
    "grafana": os.environ.get("GRAFANA_URL", "http://127.0.0.1:30300"),
}
HOST_PORTS = {name: urllib.parse.urlparse(url).port for name, url in HOSTS.items()}


def grafana_auth() -> str | None:
    """`admin:<password>` from the Secret the chart generates (never in Git)."""
    try:
        encoded = run(
            ["kubectl", "-n", NS, "get", "secret", "kube-prometheus-stack-grafana",
             "-o", "jsonpath={.data.admin-password}"],
            capture=True,
        ).strip()
        return "admin:" + base64.b64decode(encoded).decode() if encoded else None
    except Exception:
        return None
GRAFANA_AUTH = "admin:admin"


def run(cmd: list[str], capture: bool = False, check: bool = True) -> str:
    printable = " ".join(str(c) for c in cmd)
    if not capture:
        print("+ " + printable, flush=True)
    proc = subprocess.run(cmd, cwd=ROOT, text=True,
                          capture_output=capture, check=False)
    if check and proc.returncode != 0:
        if capture:
            print(proc.stdout or "", file=sys.stderr)
            print(proc.stderr or "", file=sys.stderr)
        raise SystemExit(f"command failed ({proc.returncode}): {printable}")
    return (proc.stdout or "") if capture else ""


def ensure_tools() -> None:
    missing = [t for t in ("kubectl", "helm", "docker") if not shutil.which(t)]
    if missing:
        raise SystemExit(
            "missing required tools: " + ", ".join(missing) +
            "\n  kubectl/helm: https://kubernetes.io/docs/tasks/tools/ ; docker: Docker Desktop or engine."
        )


def kind_bin() -> str:
    local = ROOT / ".bin" / ("kind.exe" if os.name == "nt" else "kind")
    if local.exists() and local.stat().st_size > 0:
        return str(local)
    found = shutil.which("kind")
    if found:
        return found

    os_name = "windows" if os.name == "nt" else ("darwin" if sys.platform == "darwin" else "linux")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    # Release assets are named kind-<os>-<arch> with no .exe, even on Windows.
    url = f"https://kind.sigs.k8s.io/dl/{KIND_VERSION}/kind-{os_name}-{arch}"

    local.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading kind {KIND_VERSION} -> {local}", flush=True)
    try:
        urllib.request.urlretrieve(url, local)
    except Exception as exc:
        local.unlink(missing_ok=True)
        raise SystemExit(
            f"could not download kind from {url}: {exc}\n"
            "Install it yourself (https://kind.sigs.k8s.io/docs/user/quick-start/#installation) "
            "and make sure `kind` is on PATH, then re-run."
        )
    try:
        local.chmod(0o755)
    except OSError:
        pass
    return str(local)


def check_host_ports() -> None:
    """Fail early, with the file to edit, instead of a raw docker port error.

    Windows in particular reserves TCP blocks (Hyper-V/WinNAT) and bind() then
    fails with WSAEACCES, which kind surfaces as `exit status 125`.
    """
    conflicts = []
    for name, port in HOST_PORTS.items():
        if port is None:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("", port))
        except OSError as exc:
            conflicts.append(f"  {name:<11} :{port}  {exc.strerror or exc}")
        finally:
            sock.close()

    if conflicts:
        raise SystemExit(
            "these host ports cannot be bound, so kind cannot publish them:\n"
            + "\n".join(conflicts)
            + "\n  Fix: change hostPort in kind/cluster.yaml (keep containerPort as the NodePort),\n"
              "       then set WEB_URL / PROM_URL / GRAFANA_URL to the new URLs and re-run."
        )


def create_cluster() -> None:
    existing = run([kind_bin(), "get", "clusters"], capture=True).split()
    if CLUSTER in existing:
        print(f"kind cluster '{CLUSTER}' already exists", flush=True)
        return
    check_host_ports()
    run([kind_bin(), "create", "cluster", "--config", "kind/cluster.yaml", "--wait", "180s"])


def build_images() -> None:
    for image, context in IMAGES:
        run(["docker", "build", "-t", image, context])
    run([kind_bin(), "load", "docker-image", *[image for image, _ in IMAGES], "--name", CLUSTER])


def helm_repos() -> None:
    for name, url in REPOS.items():
        run(["helm", "repo", "add", name, url, "--force-update"])
    run(["helm", "repo", "update"])


def helm_install() -> None:
    for release, chart, values, timeout in CHARTS:
        run([
            "helm", "upgrade", "--install", release, chart,
            "--namespace", NS, "--create-namespace",
            "-f", values,
            "--wait", "--timeout", timeout,
            "--atomic",
        ])


def generate() -> None:
    run([sys.executable, "slo/generate.py"])
    run([sys.executable, "scripts/bundle.py"])


def deploy_manifests() -> None:
    generate()
    # ConfigMaps must exist before the collectors mount them, so generated first.
    run(["kubectl", "apply", "-f", "deploy/00-namespace.yaml"])
    run(["kubectl", "apply", "-f", "deploy/generated"])
    run(["kubectl", "apply", "-f", "deploy"])


def wait_rollouts() -> None:
    for workload in ("ds/otel-agent", "deploy/otel-gateway", "deploy/orders-api", "deploy/web"):
        run(["kubectl", "-n", NS, "rollout", "status", workload, "--timeout=300s"])


def http_json(url: str, auth: str | None = None, timeout: float = 20.0):
    req = urllib.request.Request(url)
    if auth:
        token = base64.b64encode(auth.encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def grafana_proxy(uid: str, path: str, query: dict | None = None, timeout: float = 30.0):
    """Call a datasource THROUGH Grafana, so no extra port-forward is needed.

    Long-lived `kubectl port-forward` processes die quietly (pod restart, idle
    timeout) and turn into mysterious assertion failures minutes later.
    """
    url = HOSTS["grafana"].rstrip("/") + f"/api/datasources/proxy/uid/{uid}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return http_json(url, auth=grafana_auth(), timeout=timeout)


def wait_http(url: str, timeout: float = 240.0, name: str | None = None) -> None:
    label = name or url
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if 200 <= resp.status < 400:
                    print(f"  ready: {label}", flush=True)
                    return
        except Exception:
            pass
        time.sleep(3)
    raise SystemExit(f"timed out waiting for {label} ({url})")


def port_forward(target: str, local: int, remote: int) -> subprocess.Popen:
    print(f"+ kubectl port-forward {target} {local}:{remote}", flush=True)
    return subprocess.Popen(
        ["kubectl", "-n", NS, "port-forward", target, f"{local}:{remote}"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def up() -> None:
    ensure_tools()
    create_cluster()
    build_images()
    helm_repos()
    helm_install()
    deploy_manifests()
    wait_rollouts()
    wait_http(HOSTS["prometheus"] + "/-/ready", 240, "prometheus")
    wait_http(HOSTS["grafana"] + "/api/health", 240, "grafana")
    print("up: ok", flush=True)


def down() -> None:
    run([kind_bin(), "delete", "cluster", "--name", CLUSTER], check=False)


def status() -> None:
    run(["kubectl", "-n", NS, "get", "deploy,ds,svc", "-o", "wide"], check=False)
    run(["kubectl", "-n", NS, "get", "pods"], check=False)
    print("\n  web         " + HOSTS["web"])
    print("  prometheus  " + HOSTS["prometheus"])
    print("  grafana     " + HOSTS["grafana"] + "  (user admin)")
    print("  password    kubectl -n " + NS + " get secret kube-prometheus-stack-grafana "
          "-o jsonpath={.data.admin-password} | base64 -d")
    print("  tempo/loki  kubectl -n " + NS + " port-forward svc/tempo 3200:3200 / svc/loki 3100:3100")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["up", "down", "deploy", "status"])
    args = parser.parse_args()

    if args.command == "up":
        up()
    elif args.command == "down":
        down()
    elif args.command == "deploy":
        deploy_manifests()
        wait_rollouts()
    else:
        status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
