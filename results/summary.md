# Run summary — `otel-observability-as-code` (`local-kubernetes-observ`)

Executed 2026-11-27 on WSL2 Ubuntu 22.04 on Windows 11. Raw, UTC-timestamped terminal
output for everything below is in [`runs/2026-11-27/`](runs/2026-11-27/); the
machine-readable form is [`summary.json`](summary.json).

Three runs of `make PY=python3 demo` were made. **Runs[0] in `summary.json` is the
primary one** — it is the run of the code as it now stands, after the one code change
made this session (`scripts/load.py`, explained below).

| Run | Log | Code | Wall clock | Assertions |
| --- | --- | --- | --- | --- |
| **run 3 (primary)** | `runs/2026-11-27/demo-run-3.log` | with the `load.py` quiet-phase fix, warm cluster | 13 min 03 s | **6/6 PASS**, exit 0 |
| run 1 | `runs/2026-11-27/demo-run.log` | as shipped, cold cluster | 13 min 35 s | 6/6 PASS, exit 0 |
| run 2 | `runs/2026-11-27/demo-run-2.log` | as shipped, warm cluster | 7 min 13 s | 6/6 PASS, exit 0 |

```
run 3:  command : make PY=python3 demo
        start   : 2026-11-27T13:01:49Z
        end     : 2026-11-27T13:14:52Z   (783 s wall clock)
        result  : 6/6 assertions passed, DEMO PASSED, make exit code 0
        log     : runs/2026-11-27/demo-run-3.log
```

## Setup

| Item | Value |
| --- | --- |
| Host | Windows 11, Docker Desktop 29.9.3 (client 29.1.3), cgroup **v1**, 20 vCPU, 63.7 GiB RAM |
| WSL | Ubuntu 22.04.5 LTS, kernel 5.15.153.1-microsoft-standard-WSL2, 31.21 GiB visible to Docker |
| kind | v0.33.0, node image **`kindest/node:v1.34.0`** (pinned in `kind/cluster.yaml` this session) |
| Kubernetes | server v1.34.0, containerd 2.1.3, kubectl v1.36.1 (client) |
| Helm | v4.3.2 |
| Charts (not pinned in code; resolved from the registries) | kube-prometheus-stack 94.1.0 (Prometheus v0.95.2), tempo 1.24.4, loki 7.7.0 |
| OTel Collector | `otel/opentelemetry-collector-contrib:0.111.0` (agent DaemonSet + gateway Deployment) |
| Python | 3.10.12, PyYAML 6.0.3, matplotlib 3.9.2 |
| Cluster footprint | 2.917 GiB of 31.21 GiB, 15.25% CPU for the whole node container (`docker stats`) |

## Preflight (offline, before any cluster existed)

| Check | Result |
| --- | --- |
| Earlier fixes still present (`go.sum`) | `services/backend/go.sum` and `services/frontend/go.sum` (5,769 B each); extension `apps/order-api-go/go.sum`; `apps/pricing-api-go` is stdlib-only, so it correctly has none |
| `go build ./...` / `go test ./...` | both services: build OK, `[no test files]`; extension: `order-api` ok 0.004 s, `pricing-api` ok 0.003 s |
| Dockerfiles no longer run `go mod tidy` | 0 occurrences |
| Shell scripts LF | `demo/run.sh` plus the other six `demo/*.sh` and `tools/*.sh`: LF |
| SLO/dashboard/collector compilation (offline) | `slo/generate.py` → `2 SLOs, 5 burn-rate alerts`; `bundle.py` → collector configs + 2 dashboards (log: `runs/2026-11-27/offline-preflight.log`) |
| Extension pack statics | `make validate` → 169 checks passed, 0 warnings |

## What ran, in order (run 3)

| Phase | Window (UTC) | Duration | What happened |
| --- | --- | --- | --- |
| 0 bring-up | 13:01:49 → 13:02:18 | 29 s | warm cluster: `helm upgrade --wait`, ConfigMaps re-applied, 4 rollouts, Prometheus + Grafana ready (run 1 did this cold in 422 s) |
| 1 baseline | 13:02:18 → 13:04:18 | 120 s | 2,400 requests at 20.0 rps, 0.00% errors, p95 34.6 ms; tail-sampling measured on a 2-minute window |
| 2 incident | 13:04:18 → 13:13:19 | 541 s | `/fault?errors=true&latency_ms=1200`; 7,072 requests at 13.1 rps, 100.00% 5xx, p95 1233.5 ms; burn rate polled every 15 s; page fired at t+165 s |
| 3 recovery | 13:13:19 → 13:14:50 | 90 s | faults off, 1,808 requests at 20.1 rps, 0.00% errors, p95 35.1 ms |
| 4 report | 13:14:50 → 13:14:52 | 2 s | SLO table, 6 assertions, PASS/FAIL |

## Measurements (run 3, the primary run)

| Name | Value | Unit | How measured |
| --- | --- | --- | --- |
| Baseline throughput | 2,400 / 20.0 | req, req/s | `scripts/load.py`, 16 threads, `/checkout` over the kind host port 30080 |
| Baseline p95 | 34.6 | ms | same generator |
| Incident requests | 7,072 / 13.1 | req, req/s | same generator, fault switch on, full 540 s |
| Incident error ratio | 100.00 | % | same generator |
| Incident p95 | 1233.5 | ms | same generator (1,200 ms injected DB latency) |
| Recovery throughput | 1,808 / 20.1 | req, req/s | faults off |
| Tail sampling, healthy 2m window | 79.848 → 7.657 | spans/s | `sum(rate(otelcol_receiver_accepted_spans[2m]))` vs `sum(rate(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[2m]))`, from the gateway's own `:8888` metrics |
| Tail sampling reduction (healthy) | 90.41 | % | `100 * (1 - out/in)` on that window |
| Tail sampling, whole campaign | 45,110 → 30,325 | spans | `measure_sampling.measure_total()` over the campaign window |
| Tail sampling reduction (campaign) | 32.77 | % | same. Low by design: 9 minutes of 100% errors means every trace is an error trace and is kept |
| Time to detect | 165 | s | `scripts/burnrate.py` polling `/api/v1/rules` for `WebAvailabilityBurnRate1h` = firing (see caveat below) |
| Burn rate at detection | 82.19 (threshold 14.4) | x error budget | `slo:sli_error:ratio_rate1h` / `slo:error_budget:ratio` recording rules |
| Trace ↔ log join | `58c9c83d4b2f9f34d98b47c783ad4c` in 3 log lines | — | Tempo `/api/search`, each id looked up in Loki through the Grafana datasource proxy |
| PII redaction | 0 raw `@example.com`, 200 `***@***` | lines | Loki query over the run window (200 = query limit) |
| Dashboards from Git | `oac-red`, `oac-traces` | — | Grafana `/api/search?type=dash-db`, JSON from ConfigMap `oac-dashboards` |
| SLO alert rules loaded | 5 | rules | Prometheus `/api/v1/rules?type=alert` |

**Time-to-detect caveat.** By run 3 the 1-hour availability window already contained the
earlier incidents from this session, so its burn rate started at 74.37x instead of 0.
165 s is therefore the latency imposed by the `for: 2m` + 5-minute short window on an
already-hot window, not a cold-window measurement; the cold-cluster run 1 measured 180 s.
Also note that `scripts/demo.py` prints *phase elapsed* on the `time to detect` line
(541 s in this run); the authoritative value is in the assertion detail
(`WebAvailabilityBurnRate1h after 165s`). Left unfixed, listed as open issue 7.

Live-cluster evidence files (config as mounted, dashboards, rules, tail-sampling
counters, Loki lines, trace tree, resource use):
[`evidence-versions.txt`](runs/2026-11-27/evidence-versions.txt),
[`evidence-collector-config.txt`](runs/2026-11-27/evidence-collector-config.txt),
[`evidence-grafana.txt`](runs/2026-11-27/evidence-grafana.txt),
[`evidence-prometheus.txt`](runs/2026-11-27/evidence-prometheus.txt),
[`evidence-loki.txt`](runs/2026-11-27/evidence-loki.txt),
[`evidence-tempo.txt`](runs/2026-11-27/evidence-tempo.txt),
[`evidence-trace-tree.txt`](runs/2026-11-27/evidence-trace-tree.txt),
[`evidence-resources.txt`](runs/2026-11-27/evidence-resources.txt).

## Assertions (run 3, as printed)

| # | Assertion | Result | Detail from the log |
| --- | --- | --- | --- |
| 1 | tail-sampling reduction (healthy traffic) ≥ 60% | PASS | 90.41% (79.848 → 7.657 spans/s) |
| 2 | availability burn-rate alert fired during the incident | PASS | `WebAvailabilityBurnRate1h` after 165 s |
| 3 | trace → logs correlation | PASS | `58c9c83d4b2f9f34d98b47c783ad4c` in 3 log line(s) |
| 4 | PII redacted before Loki | PASS | 0 raw / 200 redacted |
| 5 | dashboards provisioned from Git | PASS | found `['oac-red', 'oac-traces']` |
| 6 | SLO burn-rate rules loaded by Prometheus | PASS | 5 rules |

## The bug this session found, and the fix

`scripts/load.py::run_phase(..., progress=False)` never waited for `stop_at`: the only
wait was `for w in workers: w.join(timeout=10)` after the worker threads were started.
With 16 threads that is 16 × 10 s = **160 s**, so a "quiet" phase returned a partial
summary after 160 s while its worker threads kept sending until `stop_at`.

How it showed up, in numbers:

| Observation | Value |
| --- | --- |
| run 1 incident (asked for 540 s) | 181 s, 2,080 requests, reported `3.9 rps` (2,080 / 540) |
| run 2 incident (asked for 540 s) | 160 s, 2,082 requests |
| probe `run_phase(duration=240, errors=on)` | returned in **160.0 s**, 2,082 requests |
| probe `run_phase(duration=200, path=/healthz)` after the fix | returned in **200.6 s**, 5,008 requests |
| run 3 incident (asked for 540 s) | 541 s, 7,072 requests, `13.1 rps` |

Fix (4 lines, in the quiet branch): wait for `stop_at` before joining. Side effects worth
knowing: on the pre-fix code the orphan threads kept hitting `/checkout` *during* the
recovery phase, so the recovery measurement was contaminated; and the "campaign" sampling
number was flattered, because a truncated incident kept fewer error traces
(65.13% of a 3-minute incident vs 32.77% of the real 9-minute one). Both pre-fix runs are
kept in the log and in `summary.json` so the difference is auditable.

## The path, with evidence

`web` → `orders-api` → `otel-agent` (DaemonSet) → `otel-gateway` → Tempo / Loki / Prometheus.

* **Two Go services, one trace.** Real trace from Tempo
  ([`evidence-trace-tree.txt`](runs/2026-11-27/evidence-trace-tree.txt)):
  `web GET /checkout` (SERVER, 12.6 ms) → `web GET /api/orders` (CLIENT, 12.5 ms) →
  `orders-api GET /api/orders` (SERVER, 11.1 ms) → `orders-api db.query orders`
  (CLIENT, 11.1 ms). 4 spans, 2 services. Every span carries `k8s.pod.name`, added by
  `k8sattributes` inside `otel-agent`, so the spans really crossed the agent.
* **Config, not clicks.** The ConfigMaps mounted in the cluster are byte-identical to the
  files in Git: `otel-agent-config` sha256 `dbdf54dd…6b69` = `collector/agent.yaml`,
  `otel-gateway-config` sha256 `e4c02715…dd3` = `collector/gateway.yaml`
  ([`evidence-collector-config.txt`](runs/2026-11-27/evidence-collector-config.txt)).
* **Tail sampling** is the `tail_sampling` block in `collector/gateway.yaml`
  (`status_code=ERROR`, latency > 500 ms, 10% probabilistic). Its effect is measured from
  the collector's own counters, and the live counters show both branches working:
  2,368 sampled decisions on `keep-errors`, 8,011 rejected by `baseline-10pct`
  ([`evidence-prometheus.txt`](runs/2026-11-27/evidence-prometheus.txt)).
* **PII redaction** is `transform/redact` in the agent (OTTL `replace_pattern`); Loki holds
  `user=***@***` and `app.api_token=[redacted]`, and zero raw addresses
  ([`evidence-loki.txt`](runs/2026-11-27/evidence-loki.txt)).
* **SLO spec → burn-rate rules.** `slo/slo.yaml` (2 SLOs) is compiled offline by
  `slo/generate.py` into `deploy/generated/slo-rules.yaml`; Prometheus loads 5 alert rules
  from it and one went `firing` at t+165 s.
* **Grafana from Git.** `grafana/dashboards/*.json` → ConfigMap `oac-dashboards`
  (label `grafana_dashboard=1`) → Grafana sidecar; datasources `oac-prometheus`,
  `oac-loki`, `oac-tempo` come from `deploy/40-grafana-datasources.yaml`
  ([`evidence-grafana.txt`](runs/2026-11-27/evidence-grafana.txt)).

Charts: [`chart-tail-sampling.png`](chart-tail-sampling.png) (spans in vs out, healthy
window and campaign) and [`chart-burn-rate.png`](chart-burn-rate.png) (burn rate vs the
14.4x page threshold, from the 15-second polls). Both carry their source footnote.

## Other issues hit

1. `helm repo add` failed once with `Get "https://prometheus-community.github.io/helm-charts/index.yaml": EOF`
   (12:20:54Z) and `helm repo update` failed once the same way (12:41:30Z). An immediate
   retry worked; `make up` is idempotent. No code change.
2. The node image had to be pinned: Docker Desktop here is cgroup v1 and kind v0.33.0's
   default node image (v1.37) refuses to start (*"kubelet is configured to not run on a
   host using cgroup v1"*). Change: `image: kindest/node:v1.34.0` in `kind/cluster.yaml`.
3. `scripts/demo.py` prints `banner("5/5 assertions")` while six assertions run (the final
   line correctly prints `6/6`), and its `time to detect` line prints phase elapsed instead
   of alert latency. Both are reporting bugs, left unfixed and listed in the README.

## What this run does not prove

* Anything cloud: object storage for Tempo/Loki, managed Prometheus/Grafana, alert routing
  to a pager, multi-replica gateways with trace-aware routing — plan-only in the README.
* Any Kubernetes version above 1.34 on this Docker Desktop (cgroup v1).
* Long-run behaviour: retention is 6 h (Tempo) / 24 h (Loki); the cluster lived ~75 min.
* Dashboard *rendering*: dashboards were listed through the Grafana API and their JSON
  inspected, not looked at in a browser.
