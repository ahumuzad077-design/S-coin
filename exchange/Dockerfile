FROM golang:1.26.7-alpine AS build
WORKDIR /src/exchange
COPY exchange/go.mod ./
COPY exchange/*.go ./
COPY exchange/cmd ./cmd
COPY exchange/migrations ./migrations
RUN go mod download
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/exchange-ops ./cmd/exchange-ops

FROM alpine:3.22
RUN apk add --no-cache ca-certificates && addgroup -S exchange && adduser -S -G exchange exchange
COPY --from=build /out/exchange-ops /usr/local/bin/exchange-ops
USER exchange
EXPOSE 8443
ENTRYPOINT ["exchange-ops"]
