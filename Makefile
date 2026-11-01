# otel-observability-as-code
# Every observable thing here is a file in this repo: the pipeline, the sampling
# policy, the redaction rules, the SLOs, the alert rules, the dashboards.
#
#   make demo     full end-to-end proof (bring-up + incident + assertions)

PY ?= python
PYTHONUNBUFFERED ?= 1
export PYTHONUNBUFFERED

.DEFAULT_GOAL := help

.PHONY: help up down deploy generate slo dashboards demo demo-fast load incident \
        recovery measure burnrate watch status clean distclean

help:
	@echo "otel-observability-as-code"
	@echo ""
	@echo "  make demo        bring up everything, run an incident, print the proof (slow, ~20 min cold)"
	@echo "  make demo-fast   same assertions, no rebuild (cluster must be up)"
	@echo "  make up          kind + helm charts + workloads (idempotent)"
	@echo "  make down        delete the kind cluster"
	@echo "  make deploy      regenerate manifests from source and kubectl apply"
	@echo ""
	@echo "  make generate    slo rules + collector ConfigMaps + dashboard ConfigMaps"
	@echo "  make slo         compile slo/slo.yaml -> deploy/generated/slo-rules.yaml"
	@echo "  make dashboards  bundle grafana/dashboards/*.json -> ConfigMap"
	@echo ""
	@echo "  make load        drive 25 rps of healthy traffic for 2 min"
	@echo "  make incident    inject 100% 5xx + 1.2s latency for 10 min"
	@echo "  make measure     spans/s before vs after tail sampling"
	@echo "  make burnrate    burn-rate table for every SLO window"
	@echo "  make watch       block until the fast burn-rate alert fires"
	@echo "  make status      pods, services, URLs"
	@echo ""
	@echo "  env overrides: WEB_URL, PROM_URL, GRAFANA_URL"

up:
	$(PY) scripts/k8s.py up

down:
	$(PY) scripts/k8s.py down

deploy: generate
	$(PY) scripts/k8s.py deploy

generate: slo dashboards

slo:
	$(PY) slo/generate.py

dashboards:
	$(PY) scripts/bundle.py

demo:
	$(PY) scripts/demo.py

demo-fast:
	$(PY) scripts/demo.py --skip-up

load:
	$(PY) scripts/load.py --rps 25 --duration 120 --label load

incident:
	$(PY) scripts/load.py --rps 25 --duration 600 --errors on --latency-ms 1200 --label incident

recovery:
	$(PY) scripts/load.py --rps 20 --duration 120 --errors off --latency-ms 0 --label recovery

measure:
	$(PY) scripts/measure_sampling.py --window 2m

burnrate:
	$(PY) scripts/burnrate.py

watch:
	$(PY) scripts/burnrate.py --wait 900

status:
	$(PY) scripts/k8s.py status

clean: down

distclean: down
	$(PY) -c "import shutil;shutil.rmtree('deploy/generated', ignore_errors=True);shutil.rmtree('.bin', ignore_errors=True)"
