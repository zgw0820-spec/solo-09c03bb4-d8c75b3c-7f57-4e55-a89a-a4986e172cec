FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RESCUE_VOLUME_DIR=/volume \
    RESCUE_CATALOG_DIR=/catalog

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl jq \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY demo ./demo
RUN chmod +x /app/demo/run_demo.sh /app/demo/run_catalog_demo.sh

RUN useradd --create-home --uid 10001 rescue \
 && mkdir -p /volume /catalog /work \
 && chown -R rescue:rescue /volume /catalog /work
# Default to the unprivileged user; docker-compose.yml overrides to root so the
# named volumes (which mount root-owned) stay writable without a pre-chown.
USER rescue

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
