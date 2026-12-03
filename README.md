# otel-observability-as-code

A local Kubernetes observability platform where **nothing is configured by hand**:
the telemetry pipeline, the sampling policy, the PII redaction rules, the SLOs, the
multi-burn-rate alerts and the dashboards are all files in this repository, and one
command proves the whole thing works.

Two small Go services (`web` -> `orders-api` -> fake DB latency) emit traces, metrics
and logs over OTLP. An `otel-agent` DaemonSet redacts PII and batches; an
`otel-gateway` Deployment makes the cluster-wide tail-sampling decision and fans out
to Prometheus, Tempo and Loki. Grafana is provisioned from Git, and the SLO specs in
`slo/slo.yaml` are compiled into Prometheus alert rules.

`make demo` brings the cluster from scratch, injects a failure, waits for the SLO
burn-rate alert to fire, and prints the measurement of how much trace volume tail
sampling saved.

> **Verified (2026-11-27):** run end to end on a **cold cluster** and twice more
> afterwards, on **WSL2 Ubuntu 22.04 on Windows 11 + Docker Desktop 29.9.3**,
> kind v0.33.0 (Kubernetes v1.34.0, `kindest/node:v1.34.0`), kube-prometheus-stack
> 94.1.0 (Prometheus v0.95.2), Tempo 1.24.4, Loki 7.7.0, OTel Collector 0.111.0 —
> **6/6 assertions passed in all three runs**, 13 min 35 s for the cold one and
> 13 min 03 s for the run quoted below (2 min baseline, 9 min incident, 90 s
> recovery). Every number in
> ["what `make demo` proves"](#what-make-demo-proves) is printed by that run's
> own stdout; raw logs, live-cluster evidence, `summary.json` and the two charts
> are in [`results/`](results/summary.md). Chart and tool versions are **not
> pinned** by `scripts/k8s.py` — the versions above are what the registry served
> on that date.

---

## Architecture

```mermaid
flowchart LR
  subgraph wl["workloads - ns: observability"]
    web["web (Go)<br/>/checkout - SLO owner"]
    api["orders-api (Go)<br/>fake DB latency + fault switch"]
  end

  web -- "OTLP/HTTP :4318" --> agent
  api -- "OTLP/HTTP :4318" --> agent

  subgraph col["collector tier"]
    agent["otel-agent - DaemonSet<br/>memory_limiter - k8sattributes<br/>transform/redact - batch"]
    gw["otel-gateway - Deployment (1 replica)<br/>memory_limiter - tail_sampling - batch"]
  end

  agent -- "OTLP/HTTP gzip" --> gw

  gw -- "OTLP/gRPC, sampled" --> tempo[("Tempo<br/>traces, 6h")]
  gw -- "loki push" --> loki[("Loki<br/>logs, 24h")]
  gw -- "exporter :8889" --> prom[("Prometheus<br/>metrics + SLO rules")]

  prom -- "scrape :8888 (collector self-metrics)" --> gw
  prom --> am["Alertmanager"]

  subgraph git["source of truth in Git"]
    slo["slo/slo.yaml<br/>Sloth-compatible"]
    gen["slo/generate.py"]
    rules["PrometheusRule<br/>multi-window burn-rate"]
    dash["grafana/dashboards/*.json"]
    bundle["scripts/bundle.py"]
    cm["ConfigMap"]
    ds["deploy/40-grafana-datasources.yaml"]
    slo --> gen --> rules
    dash --> bundle --> cm
  end

  rules --> prom
  cm --> grafana["Grafana<br/>dashboards + trace/log correlation"]
  ds --> grafana
  grafana --> prom
  grafana --> tempo
  grafana --> loki
```

### Why the pipeline is split in two tiers

| Tier | Owns | Reason |
| --- | --- | --- |
| `otel-agent` (DaemonSet) | redaction, `memory_limiter`, `batch`, `k8sattributes` | Redact as close to the workload as possible — raw emails and bearer tokens never cross a network hop, never reach the gateway, Tempo, Loki or a backup. |
| `otel-gateway` (Deployment) | `tail_sampling`, fan-out to Tempo/Loki/Prometheus | Tail sampling is stateful per trace: every span of a trace must reach the same instance. One place makes the decision, and it is the only place that can see a whole trace. |

The trace pipeline therefore looks like: **unconditional** head sampling in the SDK
(100%) → redact → **tail sampling** at the gateway → 3 backends. If you sampled at
the SDK you could not keep 100% of errors.

---

## Repository layout

```
kind/cluster.yaml                  single-node kind cluster; host ports mirror the NodePorts (30080/30090/30300)
services/backend/                  orders-api: fake DB span, fault switch, OTLP
services/frontend/                 web: /checkout, client span + W3C propagation, OTLP
collector/agent.yaml               pipeline tier 1: redact, batch, forward
collector/gateway.yaml             pipeline tier 2: tail_sampling, 3 exporters
slo/slo.yaml                       SLOs (Sloth-compatible PrometheusServiceLevel)
slo/generate.py                    compiler: SLO yaml -> multi-window burn-rate rules
grafana/dashboards/*.json          dashboards as JSON, provisioned by sidecar
deploy/                            namespace, collectors, workloads, datasources
charts/*.values.yaml               Helm values (kube-prometheus-stack, Tempo, Loki)
scripts/k8s.py                     kind + helm + kubectl plumbing (`make up`)
scripts/bundle.py                  collector configs + dashboards -> ConfigMaps
scripts/load.py                    load generator + fault injection
scripts/burnrate.py                burn-rate table, waits for an alert to fire
scripts/measure_sampling.py        spans in vs spans out of the gateway
scripts/demo.py                    `make demo`: phases + assertions + report
```

`deploy/generated/` is build output (gitignored, regenerated by `make generate`
on every `make deploy`).

---

## How to run

Prerequisites:

* **Docker** installed **and already running** (~6 GB free RAM for the cluster). The
demo does not start Docker Desktop for you — if the engine is down, `kind` fails with
`failed to connect to the docker API`.
* **kubectl** and **helm** (helm 4 works; it only warns that `--atomic` was renamed).
* **python 3.10+ with PyYAML**. The Makefile calls `python`; on Linux/WSL where the
interpreter is named `python3`, run `make PY=python3 demo`.
* **Internet on the first run**: the kind binary (downloaded to `.bin/`), the base
images, the node image and the three Helm charts are all fetched then.
* Three free host ports — **30080 / 30090 / 30300** — see
[Troubleshooting](#troubleshooting) if one is taken or reserved by the OS.

`kind` is downloaded automatically to `.bin/` if it is not on `PATH`.

```bash
make demo          # ~14 min measured: 7 min bring-up, 2 min baseline, ~3 min incident, 90 s recovery
make up            # just the cluster + charts + workloads
make down          # delete the cluster
```

While it runs:

| URL | What |
| --- | --- |
| http://127.0.0.1:30300 | Grafana, user `admin`, password from the chart Secret (see below) |
| http://127.0.0.1:30090/alerts | Prometheus alerts, `WebAvailabilityBurnRate1h` etc. |
| http://127.0.0.1:30080/checkout | the SLO-bearing endpoint |

Other useful targets:

```bash
make load          # 25 rps healthy traffic for 2 min
make incident      # 100% 5xx + 1.2s DB latency for 10 min
make recovery      # faults off
make measure       # spans/s before vs after tail sampling
make burnrate      # burn-rate table for every SLO window
make watch         # block until the fast burn-rate alert fires
make status        # pods, services, URLs
```

Useful knock-knock:

```bash
# Grafana admin password (generated by the chart, not stored in Git)
kubectl -n observability get secret kube-prometheus-stack-grafana \
  -o jsonpath='{.data.admin-password}' | base64 -d
```

```bash
curl "http://127.0.0.1:30080/fault?errors=true&latency_ms=1200"   # break it
curl "http://127.0.0.1:30080/fault?errors=false&latency_ms=0"     # fix it
```

---

## SLOs and the alerts they generate

`slo/slo.yaml` is the only file a human edits. `slo/generate.py` compiles it into
`deploy/generated/slo-rules.yaml` (a `PrometheusRule`), which Prometheus picks up
because the selector is `ruleSelectorNilUsesHelmValues: false`.

| SLO | SLI (good / total) | Objective | Budget | Windows (long+short) | Severity |
| --- | --- | --- | --- | --- | --- |
| `availability` | non-5xx `/checkout` requests | 99.5% | 0.5% | 1h+5m @ 14.4x, 6h+30m @ 6x, 3d+6h @ 1x | page, page, ticket |
| `latency` | requests faster than 300ms (p95 < 300ms) | 95% | 5% | 10m+2m @ 14.4x, 6h+30m @ 6x | page, ticket |

Burn rate is expressed in units of "budget per SLO period", so the same thresholds
work for any objective: an alert fires when `error_ratio > burnRate x (1 - objective)`
on **both** the long and the short window (`for: 2m`). That is the Google SRE
workbook multi-window multi-burn-rate pattern: the long window decides "this is real",
the short window decides "this is still happening".

For availability that means the 1h page trips at `14.4 x 0.5% = 7.2%` errors, i.e.
one hour of 100% failure after ~4.5 minutes, which is why the demo sees it fire
inside a single incident.

Generated rule names (per SLO): `slo:sli_error:ratio_rate<window>`,
`slo:objective:ratio`, `slo:error_budget:ratio`, and one alert per window pair,
e.g. `WebAvailabilityBurnRate1h`.

> **Why a local compiler instead of `sloth generate`?** The spec format is Sloth's, so
> `sloth generate -i slo/slo.yaml` works too. The demo runs with nothing but Python,
> and the compiler is 130 readable lines, which makes the window maths reviewable in
> a pull request — the interesting part is the structure, not the tool.

---

## Everything else that is code

| Concern | File | How it is applied |
| --- | --- | --- |
| Pipeline (receivers, processors, exporters) | `collector/agent.yaml`, `collector/gateway.yaml` | `scripts/bundle.py` → ConfigMaps → mounted into the collectors |
| Sampling policy | `collector/gateway.yaml` → `tail_sampling` | 100% errors, 100% >500ms, 10% of the rest |
| PII redaction | `collector/agent.yaml` → `transform/redact` | OTTL `replace_pattern` on trace attributes and log bodies |
| Metrics backends | `charts/*.values.yaml` | `helm upgrade --install` |
| Prometheus scrape jobs | `deploy/25-servicemonitors.yaml` | ServiceMonitors for the gateway's `:8889` (app metrics) and `:8888` (pipeline itself) |
| Dashboards | `grafana/dashboards/*.json` | ConfigMap labelled `grafana_dashboard=1`, Grafana sidecar in folder `otel-oac` |
| Datasources + correlation | `deploy/40-grafana-datasources.yaml` | ConfigMap labelled `grafana_datasource=1` |

### Trace ↔ logs correlation, both directions

* **Tempo → Loki**: `tracesToLogsV2.customQuery` builds a Loki line filter
  `{service_name=~".+"} |= "<traceId>"`. Every log line contains `trace_id=<hex>`
  because `services/*/telemetry.go` appends it from the active span context.
* **Loki → Tempo**: a `derivedFields` regex `trace_id=([0-9a-f]{32})` turns the id in
  the log line into a link that opens the trace.

One wrinkle worth knowing: Tempo's JSON drops a leading zero nibble, so its trace ids
can come back 31 hex chars long while the log line carries the canonical 32. The
Tempo → Loki query therefore matches `trace_id=0*<id>`, and `scripts/demo.py` zero-pads
before comparing.

`trace_id` is deliberately **not** a Loki index label: it is unique per request, so it
would shard Loki into millions of streams. A line filter plus structured metadata gives
the same click-through at a sane cardinality.

Metrics are hand-instrumented (`app.requests`, `app.requests.slow`,
`app.request.duration.seconds`) rather than relying on auto-instrumentation, so the
SLI query in `slo/slo.yaml` is a stable contract instead of a moving target.

---

## What `make demo` proves

The demo runs five phases and six assertions, and exits non-zero if any fail:

| Phase | Duration (nominal → measured 2026-11-27) | What happens |
| --- | --- | --- |
| 0 bring-up | ~5–8 min → 7 min 02 s cold / 29 s warm | kind cluster, 3 Helm releases, ConfigMaps, rollouts |
| 1 baseline | 2 min → 2 min 00 s | 20 rps of healthy `/checkout`; measure tail-sampling reduction |
| 2 incident | 540 s → 541 s observed | 25 rps with `errors=true&latency_ms=1200`; wait for the burn-rate alert (fired at t+165 s) |
| 3 recovery | 90 s → 90 s | faults off, traffic healthy again |
| 4 report | — | SLO table, assertions, PASS/FAIL |

Assertions:

1. tail-sampling reduction on healthy traffic ≥ 60%
2. `WebAvailabilityBurnRate1h` reached state `firing` during the incident
3. a trace id returned by Tempo is found in Loki (the correlation join key works)
4. zero raw `@example.com` addresses in Loki, and redacted `***@***` lines exist
5. both dashboards exist in Grafana (they came from ConfigMaps, not clicks)
6. ≥ 5 SLO burn-rate alert rules are loaded in Prometheus

Actual output of the primary 2026-11-27 run (WSL2 Ubuntu 22.04, Docker Desktop 29.9.3,
20 vCPU / 31.2 GiB VM, warm cluster, with the `load.py` fix described below), copied
verbatim from `results/runs/2026-11-27/demo-run-3.log`:

```
  baseline     2400 req   20.0 rps  err   0.00%  p95    34.6ms
  incident     7072 req   13.1 rps  err 100.00%  p95  1233.5ms
  recovery     1808 req   20.1 rps  err   0.00%  p95    35.1ms

  telemetry volume, healthy 2m window : 79.848 -> 7.657 spans/s  (90.41% reduction)
  telemetry volume, whole campaign    : 45110 -> 30325 spans  (32.77% reduction)
    (lower than the healthy number on purpose: every error and every slow trace is kept 100%)
  time to detect (fault -> alert)     : 541s of faulting traffic

  [PASS] tail-sampling reduction (healthy traffic) >= 60%
         90.41%  (79.848 -> 7.657 spans/s)
  [PASS] availability burn-rate alert fired during the incident
         WebAvailabilityBurnRate1h after 165s
  [PASS] trace -> logs correlation (trace id present in both Tempo and Loki)
         58c9c83d4b2f9f34d98b47c783ad4c found in 3 log line(s)
  [PASS] PII redacted before Loki (raw emails = 0, redacted lines > 0)
         0 raw / 200 redacted
  [PASS] dashboards provisioned from Git (ConfigMaps)
         found ['oac-red', 'oac-traces']
  [PASS] SLO burn-rate rules generated and loaded by Prometheus
         5 rules: WebAvailabilityBurnRate1h, WebAvailabilityBurnRate3d, WebAvailabilityBurnRate6h, ...
  6/6 assertions passed
DEMO PASSED
```

Two things in that output need explaining, both recorded in
[Known limitations and issues hit](#known-limitations-and-issues-hit):

* the `time to detect` line prints **phase elapsed** (541 s), not alert latency. The
  authoritative number is in the assertion detail: `WebAvailabilityBurnRate1h after 165s`.
* the campaign number (32.77%) is much lower than the healthy-window number because nine
  minutes of 100% failures means every trace is an error trace and every one is kept.

The incident phase runs at ~13 rps, not 25: with 1.2 s of injected latency and 16 client
threads, throughput is latency-bound by construction (16 / 1.23 s ≈ 13). The alert still
fires in under 3 minutes because the error *ratio* is 100%.

The two earlier runs of the same day are in the same folder: `demo-run.log` (cold clone,
as-shipped code) and `demo-run-2.log` (warm cluster). Both passed 6/6, and both show the
incident phase stopping at ~160–180 s — that is the `load.py` bug described below, which
run 3 fixes.

---

## Measuring the telemetry win

The gateway's own metrics are the measurement — no bespoke instrumentation:

```promql
# spans/s arriving at the gateway (i.e. everything the SDKs emitted)
sum(rate(otelcol_receiver_accepted_spans[2m]))

# spans/s the gateway actually wrote to Tempo
sum(rate(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[2m]))

# reduction %
100 * (1 - out / in)
```

`make measure` prints this table. Two numbers matter, and they disagree on purpose:

* **healthy traffic** (the headline): ~90% reduction. 10% of healthy traces are kept,
  so `1 - 0.10`.
* **whole campaign**: much lower, because every error trace and every slow trace is
  kept 100% — during a 100% failure incident, sampling legitimately keeps everything.
  A sampling policy that looks efficient *during an incident* is a policy that drops
  evidence.

---

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `helm upgrade` times out | Docker Desktop has too little RAM. Give the VM 6–8 GB; re-run `make up` (it is idempotent). |
| `failed to connect to the docker API at npipe:...` | Docker Desktop is not running, or its Linux engine is stopped. Start it, wait for the engine, re-run. |
| Every request takes ~2 s, and only from the host | You are using `localhost`. It resolves to `::1` first while kind publishes on IPv4, so each connection stalls before falling back. Use `127.0.0.1` (all defaults do; override with `WEB_URL`). |
| `Flag --atomic has been deprecated` | Harmless: helm 4 renamed it to `--rollback-on-failure`. |
| kind download fails on first run | No internet, or GitHub releases blocked. Install kind from <https://kind.sigs.k8s.io> and put it on `PATH`. |
| `kind create cluster` fails with `exit status 125` / `ports are not available` | The host port is taken or reserved by the OS (Windows reserves TCP blocks for Hyper-V/WinNAT and `bind()` then fails with *access denied*). `make up` pre-checks the three ports and names them. Fix: change `hostPort` in `kind/cluster.yaml` (leave `containerPort` as the NodePort) and set `WEB_URL` / `PROM_URL` / `GRAFANA_URL` to the new URLs. |
| `ImagePullBackOff` on `web`/`orders-api` | `kind load docker-image` did not run; `make up` rebuilds and reloads. |
| `otel-gateway` CrashLoopBackOff | Config rejected. `kubectl -n observability logs deploy/otel-gateway` — usually an indentation error after editing `collector/gateway.yaml`. |
| Grafana folder empty | Sidecar needs `searchNamespace: ALL` and the label `grafana_dashboard=1`; both are in `charts/kube-prometheus-stack.values.yaml` and `scripts/bundle.py`. |
| Log panels empty but `make demo` passes | The Loki stream label comes from `labels.resource` in `collector/gateway.yaml`; if a collector upgrade changes that mapping, the panels' `{service_name=...}` selector goes quiet (the demo's assertions fall back to `{job=~".+"}`). |
| `make measure` says no data | Scrape target `otel-gateway` (:8888) is down, or no traffic yet. `curl 127.0.0.1:30080/checkout` then retry. |
| Alert never fires | Check the burn rate with `make burnrate`; if the error ratio is under 7.2% the 1h page is correctly silent. |
| Tempo search returns nothing | `decision_wait: 10s` delays trace completion; wait ~15s after a request. |

---

## What I would do in production

**Plan-only:** nothing in this section is implemented or measured in this repository.
Items 2, 3 and 5 additionally need cloud services (S3/GCS, a managed Prometheus or
Grafana, a pager) that this POC deliberately does not use.

1. **Break the single-replica gateway correctly.** Tail sampling needs trace affinity:
   use the `loadbalancing` exporter with `routing_key: traceID` in front of N gateways,
   or route by trace id at the agent. Do not just scale the Deployment — you will
   silently drop spans of the same trace onto instances that never see the whole trace.
2. **Object storage, not local blocks.** Tempo → S3/GCS, Loki → S3 + boltdb-shipper,
   Prometheus → remote write or Thanos/Mimir, with real retention (30–90 days for
   traces, 13 months for SLO reporting).
3. **SLOs with an error-budget policy.** Tie each SLO to a documented consequence
   ("burn > 2x for a week freezes feature work"), and review them monthly. The windows
   here are textbook; in production you tune the page threshold to the noise floor.
4. **Alert routing as code.** Alertmanager config (inhibit rules, `severity=page` →
   pager, `severity=ticket` → backlog, per-team receivers) in Git, with a silence
   policy and runbook links that actually resolve.
5. **Terraform `grafana` provider instead of sidecar ConfigMaps** once dashboards are
   shared across teams: it gives drift detection, folders/permissions, and dashboards
   versioned independently of the Grafana release.
6. **Sampling as a cost control with tiers.** Cheap head sampling for high-volume
   services, tail sampling for the rest; add `probabilistic` per-service overrides and
   a metric on "spans dropped by policy" so a sampling change is a measured change.
7. **Cardinality governance.** `resource_to_telemetry_conversion` puts every resource
   attribute on every series. In production: allow-list attributes, drop `k8s.pod.name`
   from metrics (keep `pod` only on logs), and add recording rules for anything a
   dashboard aggregates.
8. **mTLS / auth on OTLP.** Plaintext OTLP inside the cluster is fine for a POC; in
   production terminate TLS on the collector, and use per-team tokens so one noisy
   service cannot impersonate another.
9. **Pipeline SLOs.** Alert on the telemetry path itself: `otelcol_exporter_send_failed_*`,
   queue saturation, `prometheus_tsdb_*` retention dropping samples, Loki 429s. An
   observability platform that silently drops data is worse than none.
10. **Validate config in CI.** `otelcol validate --config`, `sloth validate`,
    `promtool check rules`, `kubeconform` on manifests, plus a `kind` smoke test in
    GitHub Actions that runs a 2-minute version of `make demo`.
11. **Cost and volume budgets per team** from the sampling metrics ("GB of traces per
    service per day"), reviewed like any other budget.
12. **Redaction tested, not just configured.** Keep a fixture that sends a known email
    and token through the real pipeline and asserts it never lands in Loki/Tempo
    (the demo's assertion 4 is the seed of that test).

---

## Limitations

* **Verified on WSL2, not on a bare-metal Linux host or macOS.** The 2026-11-27 run was
  Ubuntu 22.04 under WSL2 on Windows 11 + Docker Desktop 29.9.3 (cgroup v1). On Linux/WSL
  the Makefile needs `make PY=python3 demo`. Chart versions are **not** pinned in
  `scripts/k8s.py`; that run got kube-prometheus-stack 94.1.0 / Tempo 1.24.4 / Loki
  7.7.0. Pin them if you need reproducibility — a newer chart can change pod names,
  values keys or metric names your dashboards depend on.
* `services/backend/telemetry.go` and `services/frontend/telemetry.go` are duplicated
  (~200 lines each) to keep each image self-contained. A shared Go module is the
  obvious next refactor.
* OTel Collector is pinned to `0.111.0` because `service.telemetry.metrics.address` is
  still supported there; newer releases prefer the `readers:` block.
* Logs are sent as OTLP/JSON by hand (~60 lines) because the Go logs SDK was still
  experimental; the collector accepts it as a normal OTLP log record.
* Gateway is one replica, storage is `local`/`filesystem`, retention is 6h/24h, and
  there is no auth on the OTLP receivers. All four are called out in the production
  section above.

## Known limitations and issues hit

Every item below was observed on 2026-11-27 in this repository; symptoms are quoted
from `results/runs/2026-11-27/`.

1. **A default kind node image will not start on this Docker Desktop.** cgroup v1 is
   still what Docker Desktop reports (`docker info` → `CgroupVersion=1`), and
   Kubernetes ≥ 1.35 refuses to run on it (`failCgroupV1`, KEP-5573). kind v0.33.0
   defaults to a v1.37 node image, so the cluster fails at kubelet validation with
   *"kubelet is configured to not run on a host using cgroup v1"*. Fix applied:
   `kind/cluster.yaml` now pins `image: kindest/node:v1.34.0`. Remove the pin once the
   engine runs cgroup v2.
2. **`helm repo add` / `helm repo update` fail intermittently against GitHub Pages.**
   Symptom: *"looks like `https://prometheus-community.github.io/helm-charts` is not a
   valid chart repository or cannot be reached: Get …/index.yaml: EOF"*, which aborts
   `make demo` inside `scripts/k8s.py` before anything is deployed. It hit the first
   attempt of both runs; an immediate retry succeeded. `make up` is idempotent, so
   re-running is the whole workaround — there is no retry loop in the script.
3. **The incident phase silently ran 160–180 s instead of 540 s — found and fixed.**
   `load.run_phase(..., progress=False)` never waited for `stop_at`: the only wait was
   `for w in workers: w.join(timeout=10)`, i.e. 16 × 10 s = **160 s**, so a quiet phase
   returned a partial summary while its worker threads kept sending in the background.
   Symptoms in the first two runs: 2,080 and 2,082 requests (100% 5xx) in 181 s and
   160 s, and a meaningless `3.9 rps` computed over the nominal 540 s. Fix applied: the
   quiet branch now waits for `stop_at` (4 lines in `scripts/load.py`). Verified by a
   standalone probe (asked 200 s, got 200.6 s, 5,008 requests) and by run 3 (541 s,
   7,072 requests, 13.1 rps). The pre-fix runs are kept in the log so the difference is
   auditable. Side effect worth knowing: the orphan threads used to keep hitting
   `/checkout` during the *recovery* phase, so pre-fix recovery numbers are inflated.
4. **A short incident flatters the campaign number.** Truncating the incident to 3 min
   produced a "whole campaign" saving of 65.13%; a real 9-minute total-failure incident
   gives **32.77%**, because every error trace is kept at 100%. Only the healthy-window
   number (90.41%) is comparable across runs — it always measures 2 minutes of healthy
   traffic.
5. **`otelcol_receiver_accepted_spans` reads 0 once traffic stops.** The `rate(...[2m])`
   queries behind `make measure` go to zero ~2 minutes after the load phase ends; use
   `increase(...[30m])` for a campaign total
   (`results/runs/2026-11-27/evidence-prometheus.txt` shows both forms).
6. **Two reporting bugs in `scripts/demo.py` (left unfixed).** (a) It prints
   `banner("5/5 assertions")` while six assertions run, and the summary line correctly
   prints `6/6 assertions passed`. (b) Its `time to detect (fault -> alert)` line prints
   `incident_elapsed` — the phase duration, 541 s in run 3 — instead of
   `fired[…] - incident_started`, which is 165 s and is what the assertion detail line
   correctly reports. Both are display-only, so the logs are left matching the code.
7. **`KIND_VERSION = "v0.24.0"` in `scripts/k8s.py` is only the download fallback.**
   When `kind` is already on `PATH` (v0.33.0 here) that constant is never used, which is
   why the node image had to be pinned in `kind/cluster.yaml` instead (item 1).
8. **No offline test target.** `make` has no `test` target: the only pre-cluster checks
   are `python slo/generate.py`, `python scripts/bundle.py` and `go build ./...` in each
   service (both services have no `_test.go` files, so `go test ./...` reports
   `[no test files]`).

---

## Resume bullets

Every number below is printed by `make demo` (reference-run values inlined);
substitute yours from your own run.

* Built a GitOps observability platform on **kind** where the OTel Collector
  (agent + gateway), Prometheus, Tempo, Loki and Grafana are entirely version-controlled,
  with a single `make demo` that proves the pipeline end to end in 13 minutes on a
  laptop (6/6 assertions, cold and warm cluster).
* Cut trace write volume by **90.41%** (**79.848 → 7.657 spans/s**, measured from the
  collector's own metrics over a 2-minute healthy window) with a tail-sampling policy
  that keeps **100% of error and >500ms traces** and 10% of the rest — 32.77% across a
  full 9-minute total-failure incident, because every error trace is kept by design.
* Encoded **99.5% availability** and **p95 < 300ms** SLOs as Sloth-compatible YAML and
  generated **5 multi-window multi-burn-rate alerts** (14.4x/1h+5m …) with a 130-line
  compiler; the fast-burn page fired **165 seconds** after fault injection, replacing a
  static threshold with error-budget-aware paging.
* Shipped PII redaction as collector configuration and proved it: **0 raw email
  addresses** in Loki across an 11,280-request run (200 sampled lines all showed
  `***@***`), with trace↔log correlation (`trace_id` on every log line) reducing a
  frontend→DB investigation to one click.
