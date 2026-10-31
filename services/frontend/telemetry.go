package main

// Telemetry bootstrap shared by both demo services.
//
// Traces and metrics use the stable OTel SDK APIs. Logs are shipped as
// OTLP/JSON over the same collector endpoint because the Go logs SDK was still
// experimental when this POC was written; the encoding below is the plain OTLP
// wire format, so the collector sees it as a normal OTLP log record.
//
// This file is duplicated in services/backend on purpose: two self-contained
// binaries keep the POC buildable without a shared module and a Docker build
// context that spans both services.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	otelmetric "go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

type telemetryHandle struct {
	Tracer   trace.Tracer
	Meter    otelmetric.Meter
	Logs     *logClient
	shutdown []func(context.Context) error
}

func (t *telemetryHandle) Shutdown(ctx context.Context) error {
	errs := make([]error, 0, len(t.shutdown))
	for _, fn := range t.shutdown {
		errs = append(errs, fn(ctx))
	}
	return errors.Join(errs...)
}

func setupTelemetry(ctx context.Context, serviceName string) (*telemetryHandle, error) {
	endpoint := os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
	if endpoint == "" {
		endpoint = "http://localhost:4318"
	}
	u, err := url.Parse(endpoint)
	if err != nil {
		return nil, fmt.Errorf("parse OTEL_EXPORTER_OTLP_ENDPOINT %q: %w", endpoint, err)
	}

	res, err := resource.NewWithAttributes("",
		attribute.String("service.name", serviceName),
		attribute.String("service.namespace", "otel-oac"),
		attribute.String("deployment.environment", "demo"),
	)
	if err != nil {
		return nil, fmt.Errorf("build resource: %w", err)
	}

	traceOpts := []otlptracehttp.Option{otlptracehttp.WithEndpoint(u.Host)}
	metricOpts := []otlpmetrichttp.Option{otlpmetrichttp.WithEndpoint(u.Host)}
	if u.Scheme != "https" {
		traceOpts = append(traceOpts, otlptracehttp.WithInsecure())
		metricOpts = append(metricOpts, otlpmetrichttp.WithInsecure())
	}

	traceExp, err := otlptracehttp.New(ctx, traceOpts...)
	if err != nil {
		return nil, fmt.Errorf("trace exporter: %w", err)
	}
	tp := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(traceExp),
		sdktrace.WithResource(res),
		// 100% head sampling: the gateway does the tail sampling decision, and it
		// can only keep 100% of the errors if it sees all of them.
		sdktrace.WithSampler(sdktrace.ParentBased(sdktrace.TraceIDRatioBased(1.0))),
	)
	otel.SetTracerProvider(tp)
	otel.SetTextMapPropagator(propagation.TraceContext{})

	metricExp, err := otlpmetrichttp.New(ctx, metricOpts...)
	if err != nil {
		return nil, fmt.Errorf("metric exporter: %w", err)
	}
	mp := sdkmetric.NewMeterProvider(
		sdkmetric.WithResource(res),
		sdkmetric.WithReader(sdkmetric.NewPeriodicReader(metricExp, sdkmetric.WithInterval(5*time.Second))),
	)
	otel.SetMeterProvider(mp)

	logs := &logClient{
		url:         u.Scheme + "://" + u.Host + "/v1/logs",
		serviceName: serviceName,
		httpClient:  &http.Client{Timeout: 3 * time.Second},
		sem:         make(chan struct{}, 64),
	}

	return &telemetryHandle{
		Tracer: tp.Tracer(serviceName),
		Meter:  mp.Meter(serviceName),
		Logs:   logs,
		shutdown: []func(context.Context) error{
			tp.Shutdown,
			mp.Shutdown,
		},
	}, nil
}

// --- minimal OTLP/JSON log client -------------------------------------------

type otlpString struct {
	StringValue string `json:"stringValue"`
}

type otlpKV struct {
	Key   string     `json:"key"`
	Value otlpString `json:"value"`
}

type otlpScope struct {
	Name string `json:"name"`
}

type otlpLogRecord struct {
	TimeUnixNano   string     `json:"timeUnixNano"`
	SeverityNumber int        `json:"severityNumber"`
	SeverityText   string     `json:"severityText"`
	Body           otlpString `json:"body"`
	Attributes     []otlpKV   `json:"attributes,omitempty"`
	TraceID        string     `json:"traceId,omitempty"`
	SpanID         string     `json:"spanId,omitempty"`
}

type otlpScopeLogs struct {
	Scope      otlpScope       `json:"scope"`
	LogRecords []otlpLogRecord `json:"logRecords"`
}

type otlpResource struct {
	Attributes []otlpKV `json:"attributes"`
}

type otlpResourceLogs struct {
	Resource  otlpResource    `json:"resource"`
	ScopeLogs []otlpScopeLogs `json:"scopeLogs"`
}

type otlpLogsPayload struct {
	ResourceLogs []otlpResourceLogs `json:"resourceLogs"`
}

type logClient struct {
	url         string
	serviceName string
	httpClient  *http.Client
	sem         chan struct{}
}

// Emit sends one log record. trace_id/span_id are put in the body so Loki can be
// joined back to Tempo with a plain line filter (no high-cardinality trace_id
// label index).
func (l *logClient) Emit(ctx context.Context, severityText string, severityNumber int, msg string, attrs map[string]string) {
	sc := trace.SpanContextFromContext(ctx)

	body := msg
	if sc.IsValid() {
		body = fmt.Sprintf("%s trace_id=%s span_id=%s", msg, sc.TraceID(), sc.SpanID())
	}

	rec := otlpLogRecord{
		TimeUnixNano:   strconv.FormatInt(time.Now().UnixNano(), 10),
		SeverityNumber: severityNumber,
		SeverityText:   severityText,
		Body:           otlpString{StringValue: body},
	}
	if sc.IsValid() {
		rec.TraceID = sc.TraceID().String()
		rec.SpanID = sc.SpanID().String()
	}
	for k, v := range attrs {
		rec.Attributes = append(rec.Attributes, otlpKV{Key: k, Value: otlpString{StringValue: v}})
	}

	payload := otlpLogsPayload{ResourceLogs: []otlpResourceLogs{{
		Resource: otlpResource{Attributes: []otlpKV{
			{Key: "service.name", Value: otlpString{StringValue: l.serviceName}},
			{Key: "service.namespace", Value: otlpString{StringValue: "otel-oac"}},
			{Key: "deployment.environment", Value: otlpString{StringValue: "demo"}},
		}},
		ScopeLogs: []otlpScopeLogs{{Scope: otlpScope{Name: l.serviceName}, LogRecords: []otlpLogRecord{rec}}},
	}}}

	buf, err := json.Marshal(payload)
	if err != nil {
		return
	}

	// Bounded concurrency: dropping a log line under extreme back-pressure is
	// better than blocking a request handler on the collector.
	select {
	case l.sem <- struct{}{}:
		go func() {
			defer func() { <-l.sem }()
			l.post(buf)
		}()
	default:
	}
}

func (l *logClient) post(body []byte) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, l.url, bytes.NewReader(body))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := l.httpClient.Do(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)
}
