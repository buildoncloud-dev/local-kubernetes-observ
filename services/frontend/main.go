package main

// web: the user-facing hop. It owns the availability and latency SLOs, calls
// orders-api with W3C trace context, and exposes the fault switch the load
// script drives.

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	otelmetric "go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

const slowThreshold = 300 * time.Millisecond

type app struct {
	tracer      trace.Tracer
	reqs        otelmetric.Int64Counter
	slow        otelmetric.Int64Counter
	dur         otelmetric.Float64Histogram
	logs        *logClient
	client      *http.Client
	backendURL  string
	backendHost string
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(code int) {
	r.status = code
	r.ResponseWriter.WriteHeader(code)
}

func main() {
	ctx := context.Background()
	handle, err := setupTelemetry(ctx, env("OTEL_SERVICE_NAME", "web"))
	if err != nil {
		log.Fatalf("telemetry: %v", err)
	}

	reqs, err := handle.Meter.Int64Counter("app.requests", otelmetric.WithDescription("HTTP requests handled"))
	if err != nil {
		log.Fatalf("counter app.requests: %v", err)
	}
	slow, err := handle.Meter.Int64Counter("app.requests.slow", otelmetric.WithDescription("Requests slower than the latency SLO threshold"))
	if err != nil {
		log.Fatalf("counter app.requests.slow: %v", err)
	}
	dur, err := handle.Meter.Float64Histogram("app.request.duration.seconds", otelmetric.WithDescription("Server-side request duration"))
	if err != nil {
		log.Fatalf("histogram app.request.duration.seconds: %v", err)
	}

	backend := env("BACKEND_URL", "http://localhost:8080")
	a := &app{
		tracer:      handle.Tracer,
		reqs:        reqs,
		slow:        slow,
		dur:         dur,
		logs:        handle.Logs,
		client:      &http.Client{Timeout: 3 * time.Second},
		backendURL:  strings.TrimRight(backend, "/"),
		backendHost: strings.TrimPrefix(strings.TrimPrefix(backend, "http://"), "https://"),
	}

	mux := http.NewServeMux()
	mux.Handle("/checkout", a.instrument(http.HandlerFunc(a.handleCheckout)))
	mux.Handle("/fault", a.instrument(http.HandlerFunc(a.handleFault)))
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, "ok")
	})

	srv := &http.Server{Addr: ":8080", Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go func() {
		log.Printf("web listening on %s backend=%s", srv.Addr, a.backendURL)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Fatalf("listen: %v", err)
		}
	}()

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = srv.Shutdown(shutdownCtx)
	if err := handle.Shutdown(shutdownCtx); err != nil {
		log.Printf("telemetry shutdown: %v", err)
	}
}

func (a *app) instrument(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		route := r.URL.Path
		email := fakeEmail()
		token := fakeToken()

		ctx := otel.GetTextMapPropagator().Extract(r.Context(), propagation.HeaderCarrier(r.Header))
		ctx, span := a.tracer.Start(ctx, r.Method+" "+route,
			trace.WithSpanKind(trace.SpanKindServer),
			trace.WithAttributes(
				attribute.String("http.request.method", r.Method),
				attribute.String("url.path", route),
				attribute.String("user.email", email),
				attribute.String("http.request.header.authorization", "Bearer "+token),
				attribute.String("app.api_token", token),
			))
		defer span.End()

		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r.WithContext(ctx))

		elapsed := time.Since(start)
		class := statusClass(rec.status)

		a.reqs.Add(ctx, 1, otelmetric.WithAttributes(
			attribute.String("route", route),
			attribute.String("status_class", class),
		))
		a.dur.Record(ctx, elapsed.Seconds(), otelmetric.WithAttributes(
			attribute.String("route", route),
			attribute.String("status_class", class),
		))
		if elapsed >= slowThreshold {
			a.slow.Add(ctx, 1, otelmetric.WithAttributes(attribute.String("route", route)))
		}

		span.SetAttributes(
			attribute.Int("http.response.status_code", rec.status),
			attribute.String("status_class", class),
		)
		if rec.status >= 500 {
			span.SetStatus(codes.Error, "server error")
		}

		a.logs.Emit(ctx, "INFO", 9, fmt.Sprintf("method=%s route=%s status=%d duration_ms=%d user=%s",
			r.Method, route, rec.status, elapsed.Milliseconds(), email),
			map[string]string{
				"user.email": email,
				"url.path":   route,
			})
	})
}

// handleCheckout is the SLI-bearing route: one server span, one client span to
// orders-api, one propagated trace.
func (a *app) handleCheckout(w http.ResponseWriter, r *http.Request) {
	ctx, span := a.tracer.Start(r.Context(), "GET /api/orders",
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(
			attribute.String("http.request.method", http.MethodGet),
			attribute.String("url.full", a.backendURL+"/api/orders"),
			attribute.String("server.address", a.backendHost),
		))
	defer span.End()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, a.backendURL+"/api/orders", nil)
	if err != nil {
		span.RecordError(err)
		span.SetStatus(codes.Error, "build request")
		http.Error(w, `{"error":"internal"}`, http.StatusInternalServerError)
		return
	}
	otel.GetTextMapPropagator().Inject(ctx, propagation.HeaderCarrier(req.Header))

	resp, err := a.client.Do(req)
	if err != nil {
		span.RecordError(err)
		span.SetStatus(codes.Error, "backend unreachable")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadGateway)
		fmt.Fprint(w, `{"error":"backend_unreachable"}`)
		return
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))

	if resp.StatusCode >= 500 {
		span.SetStatus(codes.Error, "backend returned 5xx")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		fmt.Fprint(w, `{"error":"checkout_failed"}`)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	fmt.Fprint(w, `{"status":"ok","items":1}`)
}

// handleFault proxies the demo's fault switch to orders-api, so the load script
// only needs the one host-facing endpoint.
func (a *app) handleFault(w http.ResponseWriter, r *http.Request) {
	url := a.backendURL + "/fault?" + r.URL.RawQuery
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, url, nil)
	if err != nil {
		http.Error(w, `{"error":"internal"}`, http.StatusInternalServerError)
		return
	}
	resp, err := a.client.Do(req)
	if err != nil {
		http.Error(w, `{"error":"backend_unreachable"}`, http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(resp.StatusCode)
	_, _ = io.Copy(w, resp.Body)
}

func statusClass(code int) string {
	switch {
	case code >= 500:
		return "5xx"
	case code >= 400:
		return "4xx"
	case code >= 300:
		return "3xx"
	default:
		return "2xx"
	}
}

var emailUsers = []string{"alice", "bob", "carol", "dave", "erin"}

func fakeEmail() string {
	return emailUsers[randIntn(len(emailUsers))] + "@example.com"
}

func fakeToken() string {
	return "tok_" + strconv.FormatInt(randInt63(), 36)
}

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

var (
	randMu  sync.Mutex
	randSrc = time.Now().UnixNano()
)

// Tiny deterministic-cheap PRNG so we do not pull math/rand's global state into
// both services differently; locking keeps it race-free under concurrent requests.
func randInt63() int64 {
	randMu.Lock()
	defer randMu.Unlock()
	randSrc = randSrc*6364136223846793005 + 1442695040888963407
	v := randSrc >> 1
	if v < 0 {
		v = -v
	}
	return v
}

func randIntn(n int) int {
	if n <= 0 {
		return 0
	}
	return int(randInt63() % int64(n))
}
