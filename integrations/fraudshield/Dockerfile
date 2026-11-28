FROM python:3.12-slim
ARG BUILD_SHA=local
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FRAUDSHIELD_PUBLIC_MODE=1 \
    FRAUDSHIELD_ENV=production \
    FRAUDSHIELD_RELEASE_SHA=${BUILD_SHA} \
    FRAUDSTOP_DB=/data/fraudstop.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
RUN mkdir -p ./web
COPY web/index.html web/dark.css web/worldbank.js web/enterprise-console.js web/manus-routes.json web/bank-portal.html web/bank-portal.css web/bank-portal.js ./web/
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data
VOLUME ["/data"]
USER appuser
EXPOSE 3000
LABEL org.opencontainers.image.title="FraudShield AI" \
      org.opencontainers.image.revision="${BUILD_SHA}"
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-3000}"]
