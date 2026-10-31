package main

// orders-api: the "backend" hop. It fakes a database call (latency) and can be
// told to fail, which is what the load script uses to burn the error budget.

import (
	"context"
	"errors"
	"fmt"
	"log"
	"math/rand"
	"net/http"
	"os"
	"os/signal"
	"strconv"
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

type faultState struct {
	mu        sync.RWMutex
	errors    bool
	latencyMs int
}

func (f *faultState) get() (bool, int) {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return f.errors, f.latencyMs
}

func (f *faultState) set(errs bool, latencyMs int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.errors, f.latencyMs = errs, latencyMs
}

type app struct {
	tracer trace.Tracer
	reqs   otelmetric.Int64Counter
	slow   otelmetric.Int64Counter
	dur    otelmetric.Float64Histogram
	logs   *logClient
	faults *faultState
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
	handle, err := setupTelemetry(ctx, env("OTEL_SERVICE_NAME", "orders-api"))
	if err != nil {
		log.Fatalf("telemetry: %v", err)
	}

	// Metric names are chosen so the collector's Prometheus exporter renders them
	// as app_requests_total / app_requests_slow_total / app_request_duration_seconds.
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

	a := &app{tracer: handle.Tracer, reqs: reqs, slow: slow, dur: dur, logs: handle.Logs, faults: &faultState{}}

	mux := http.NewServeMux()
	mux.Handle("/api/orders", a.instrument(http.HandlerFunc(a.handleOrders)))
	mux.Handle("/fault", a.instrument(http.HandlerFunc(a.handleFault)))
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, "ok")
	})

	srv := &http.Server{Addr: ":8080", Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go func() {
		log.Printf("orders-api listening on %s", srv.Addr)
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

// instrument is the single place where RED metrics, the server span and the log
// line are produced, so every route is measured the same way.
func (a *app) instrument(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		route := r.URL.Path
		email := fakeEmail()
		token := fakeToken()

		// Extract the W3C context the frontend injected, so this span joins the
		// same trace instead of starting a new one.
		ctx := otel.GetTextMapPropagator().Extract(r.Context(), propagation.HeaderCarrier(r.Header))
		ctx, span := a.tracer.Start(ctx, r.Method+" "+route,
			trace.WithSpanKind(trace.SpanKindServer),
			trace.WithAttributes(
				attribute.String("http.request.method", r.Method),
				attribute.String("url.path", route),
				// PII / secret attributes on purpose: the collector redacts them.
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
			map[string]string{"user.email": email, "url.path": route, "app.api_token": token})
	})
}

func (a *app) handleOrders(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	failing, extraLatencyMs := a.faults.get()
	email := fakeEmail()

	ctx, span := a.tracer.Start(ctx, "db.query orders",
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(
			attribute.String("db.system", "postgresql"),
			attribute.String("db.operation", "SELECT"),
			attribute.String("db.sql.table", "orders"),
		))
	defer span.End()

	dbMs := 8 + rand.Intn(25) + extraLatencyMs
	time.Sleep(time.Duration(dbMs) * time.Millisecond)
	span.SetAttributes(attribute.Int("db.duration_ms", dbMs))

	if failing {
		err := errors.New("pq: connection pool exhausted")
		span.RecordError(err)
		span.SetStatus(codes.Error, "db pool exhausted")
		a.logs.Emit(ctx, "ERROR", 17,
			fmt.Sprintf("orders query failed user=%s reason=pool_exhausted db_ms=%d", email, dbMs),
			map[string]string{"user.email": email, "error.type": "pool_exhausted"})

		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		fmt.Fprint(w, `{"error":"orders_unavailable"}`)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"orders":[{"id":"ord_%d","status":"pending"}],"db_ms":%d}`, 1000+rand.Intn(9000), dbMs)
}

// handleFault is the demo's control surface: ?errors=true&latency_ms=1200
func (a *app) handleFault(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	errs, latMs := a.faults.get()

	if v := q.Get("errors"); v != "" {
		errs = v == "true" || v == "1"
	}
	if v := q.Get("latency_ms"); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			latMs = n
		}
	}
	a.faults.set(errs, latMs)

	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"errors":%t,"latency_ms":%d}`+"\n", errs, latMs)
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
	return emailUsers[rand.Intn(len(emailUsers))] + "@example.com"
}

func fakeToken() string {
	return "tok_" + strconv.FormatInt(rand.Int63(), 36)
}

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}
