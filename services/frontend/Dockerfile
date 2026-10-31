# Build stage: `go mod tidy` resolves the OTel SDK versions, so the POC does not
# ship a go.sum that can drift out of date between the cluster and the laptop.
FROM golang:1.25-alpine AS build
WORKDIR /src
ENV CGO_ENABLED=0 GOTOOLCHAIN=auto
COPY go.mod ./
COPY *.go ./
RUN go mod tidy && go build -trimpath -ldflags="-s -w" -o /out/app .

FROM alpine:3.20
RUN adduser -D -u 10001 app && apk add --no-cache ca-certificates
COPY --from=build /out/app /app
USER app
EXPOSE 8080
ENTRYPOINT ["/app"]
