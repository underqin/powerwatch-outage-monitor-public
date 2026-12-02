FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd --gid 10001 powerwatch && useradd --uid 10001 --gid 10001 --no-create-home powerwatch
COPY app.py customer_api.py rules.json ./
COPY monitor/ monitor/
COPY static/ static/
COPY prompts/ prompts/
COPY docs/customer-api.openapi.json docs/customer-api.openapi.json
COPY deploy/container-health.py /app/container-health.py
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 CMD ["python", "/app/container-health.py"]
CMD ["python", "app.py", "--data-dir", "/data"]
