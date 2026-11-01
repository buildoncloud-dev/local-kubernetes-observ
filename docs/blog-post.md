# Everything is green and every SLI is empty

I wanted to test a claim I keep making in reviews: that a whole observability stack —
pipeline, sampling, redaction, SLOs, alerts, dashboards — can live in Git and come up on
a laptop with one command, and prove itself.

So I built it: a kind cluster, two small Go services, an OpenTelemetry Collector in an
agent/gateway split, Prometheus, Tempo, Loki, Grafana, SLOs compiled from YAML into
burn-rate alert rules, and a load generator that breaks things on purpose. Thirty-two
files, no cloud account, `make demo` at the end.

This is about the design decisions I made, one failure that took longer than it should
have, and the numbers the final cold run printed.

## Design decisions and what they cost

**Two collector tiers.** An `otel-agent` DaemonSet receives OTLP, redacts emails and
tokens, batches, and forwards. An `otel-gateway` Deployment makes the sampling decision
and fans out to Tempo, Loki and a Prometheus scrape endpoint. Redaction belongs as close
to the workload as possible, because everything downstream is a copy. The gateway exists
because tail sampling is stateful per trace — every span of a trace has to reach the
same process.

That forces a trade-off I'd rather state than hide: the gateway is one replica. Scaling
it without trace-aware routing would silently split traces and the sampler would decide
on fragments.

**100% head sampling, then tail sampling.** If the SDK sampled, the gateway could not
keep 100% of error traces — it would never see the ones dropped early. So the SDK samples
at 1.0, errors and traces over 500ms are kept unconditionally, and 10% of the rest
survives. The gateway therefore sees all the volume, which is why `memory_limiter` sits
first in both pipelines.

**Hand-instrumented metrics instead of auto-instrumentation.** Three metrics:
`app.requests`, `app.requests.slow`, and an `app.request.duration.seconds` histogram.
More code than a one-line middleware, but the SLI query in `slo/slo.yaml` becomes a
contract I own. Auto-instrumentation gives you a name that changes when semantic
conventions do, and then your alert silently matches nothing.

**Logs as OTLP/JSON, written by hand.** Go's logs SDK was still experimental, and I
preferred a stable wire format to a moving API for two services. It's about sixty lines,
and it forced a decision I'd have made anyway: the trace id goes into the log body
explicitly, which is what makes the Loki → Tempo link work without indexing a
per-request id as a label.

**A local SLO compiler.** `slo/slo.yaml` is Sloth-compatible, but I run my own ~140-line
compiler instead of `sloth generate`. Trade-off: I maintain the compiler. Benefit: no
external binary, and the window math is reviewable in a pull request. The availability
SLO burns 0.5% of budget, so 14.4x burn is 7.2% errors — which is why a five-minute
incident can page.

**Dashboards as JSON ConfigMaps, not Terraform.** Two dashboards don't justify a
provider, a state file and a lock. Fifty dashboards across five teams do. I'd switch.

**Deliberate gaps.** Local filesystem storage, 6h traces, 24h logs, no auth on OTLP.
Fine for a POC, listed as production work rather than implied.

## The failure worth writing about

None of the interesting bugs threw an error. This one is the clearest example.

After bring-up, the services served 200s, traces showed up in Tempo, logs showed up in
Loki — and every SLO panel was empty. `app_requests_total` didn't exist in Prometheus.

The pipeline was fine. Curling `:8889/metrics` on the gateway showed
`app_requests_total` with `service_name="web"`, `route="/checkout"` and
`status_class="2xx"` attached. `/api/v1/targets` had no job for the collector at all.

I had put the scrape config in the Helm values under
`prometheus.prometheusSpec.extraScrapeConfigs`. That key does not exist in the
Prometheus CRD. The custom resource was accepted, the operator reconciled it, and the
unknown field was pruned by structural schema validation — no warning anywhere.
`kubectl get prometheus ... -o jsonpath='{.spec.extraScrapeConfigs}'` returned an empty
string, which is how I finally believed it.

The fix was to stop pushing free-form scrape config through values and use
ServiceMonitors: two of them, one per gateway port (`:8889` for converted application
metrics, `:8888` for the collector's own). The API server validates a ServiceMonitor,
so a typo is a rejected apply instead of a silent no-op.

There was a second-order effect worth more than the fix. A ServiceMonitor derives the
`job` label from the Service, so targets came up as `job="otel-gateway"` — not the name
I had hardcoded in the measurement script and the dashboards. I had written PromQL
against a scrape label I didn't control. The queries now filter on metric names and on
labels my own pipeline sets.

Seventeen other things broke on the way to a clean cold run: an OTTL regex whose
backslash escapes are illegal in OTTL strings (the agent crashlooped on it); the gateway
rejecting a `labels` block its Loki exporter no longer has; Grafana refusing to start
because two datasources were marked default; `localhost` resolving to `::1` first on
Windows while kind publishes IPv4; Tempo returning 31-character trace ids because its
JSON drops a leading zero. The common thread: config layers that fail open.

## Results

The final run was a fresh clone against a cold cluster.

```
baseline  2400 req  20.0 rps  err   0.00%  p95    46.3ms
incident  2079 req   3.9 rps  err 100.00%  p95  1250.3ms
recovery  1808 req  20.1 rps  err   0.00%  p95    47.2ms

tail sampling, healthy 2m window : 72.718 -> 6.851 spans/s  (90.58% reduction)
tail sampling, whole campaign    : 34677  -> 14203 spans    (59.04% reduction)
fault injection -> alert firing  : 225s
raw email addresses in 200 Loki lines: 0
6/6 assertions passed, ~20 minutes (5 bring-up, 13 load)
```

The 90.58% is the honest headline: healthy traffic, 10% keep rate, roughly nine of ten
spans never reach storage. The campaign number is lower on purpose — during a total
outage the policy keeps every error trace, and a sampling policy that looks efficient
*while you are failing* is dropping evidence.

The incident ran at 3.9 rps rather than the 25 the generator targets, because 1.2
seconds of injected latency against 16 client threads is latency-bound. The alert still
fired after 225 seconds of faulting traffic, since what matters is the error ratio, not
the request count. And the part I did not expect to be clean: zero raw addresses in
Loki, because emails are redacted before they leave the node — the copies in Tempo and
Loki never contained them.

## What I'd change in production

- **Scale the gateway with trace affinity.** The `loadbalancing` exporter with
  `routing_key: traceID`, not a bare `replicas: 4`.
- **Object storage and real retention.** S3/GCS for Tempo and Loki, remote write for
  Prometheus, 30–90 days of traces, 13 months of SLO history.
- **Validate config in CI.** `otelcol validate`, `promtool check rules`, `kubeconform`,
  pinned chart versions, and a two-minute kind smoke test that asserts scrape targets are
  up — that one assertion would have caught the CRD bug in a minute.
- **Control cardinality.** `resource_to_telemetry_conversion` puts every resource
  attribute on every series, including `k8s.pod.name`. Allow-list attributes for
  metrics; keep the pod on logs only.
- **mTLS and per-team tokens on OTLP.** Plaintext inside the cluster is fine for a POC,
  wrong with more than one team.
- **SLOs for the pipeline itself.** Send failures, queue saturation, Loki 429s,
  retention silently dropping samples.
- **Redaction as a test, not a config.** Send a known email and token through the real
  pipeline on every config change and assert neither lands in Loki or Tempo. The demo's
  assertion is the seed; it belongs in CI.
- **Alertmanager routing and runbooks as code**, plus an error-budget policy that says
  what happens when burn stays at 2x for a week.

The stack itself was the easy part. What took the time was how many layers will accept
configuration and do nothing with it — which is, more or less, the argument for writing
all of this down in Git in the first place.
